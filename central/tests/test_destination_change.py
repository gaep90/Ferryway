"""Destination change of a stack with copies (owner decision of 11 Dec): the two-repository
restic command, the snapshot mapping, and the "move" operation with real restic 0.20.0 on local
repositories (``./dev py-test-restic``): copy, verify, switch, forget and prune; the new
repository created with the old one's chunker parameters; cancel and failures undo the new
side; a restart continues before and after the switch; refusals while the repositories are in
use. Every value is invented (node-example, example.test)."""

import asyncio
import json
import os
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.db.models import AuditEntry, Operation
from ferryway_central.db.models_destinations import (
    Destination,
    Repository,
    StackDestination,
)
from ferryway_central.db.models_operations import (
    BackupCopy,
    LockMode,
    LockResource,
    OperationStep,
    ResourceLock,
)
from ferryway_central.db.models_restore import Restore
from ferryway_central.destinations import repositories
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.maintenance import restic as mr
from ferryway_central.moves import service as moves
from ferryway_central.moves.service import DestinationChangeService, build_mapping
from tests.maintenance_fixtures import RESTIC, MRuntime, Rounds, add_copy, make_world

T0 = datetime(2026, 11, 2, 3, 0, tzinfo=UTC)
needs_restic = pytest.mark.skipif(not RESTIC, reason="restic not available (./dev py-test-restic)")


# --- pure parts ------------------------------------------------------------------------------


def test_pair_command_gives_each_repository_its_own_remote() -> None:
    target = mr.Command(
        "/usr/bin/restic",
        ["-o", "rclone.program=/usr/bin/rclone", "-r", "rclone:DEST:share/root/repos/b"],
        {
            "PATH": "/bin",
            "RESTIC_PASSWORD": "test-only-target-pass",
            "RCLONE_CONFIG_DEST_TYPE": "smb",
            "RCLONE_CONFIG_DEST_PASS": "test-only-obscured-1",
            "RCLONE_CA_CERT": "/run/ca-target.pem",
        },
        ["test-only-target-pass", "test-only-obscured-1"],
    )
    source = mr.Command(
        "/usr/bin/restic",
        ["-o", "rclone.program=/usr/bin/rclone", "-r", "rclone:DEST:bucket/root/repos/a"],
        {
            "PATH": "/bin",
            "RESTIC_PASSWORD": "test-only-source-pass",
            "RCLONE_CONFIG_DEST_TYPE": "s3",
            "RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY": "test-only-s3-secret",
            "RCLONE_CA_CERT": "/run/ca-source.pem",
        },
        ["test-only-source-pass", "test-only-s3-secret"],
    )
    pair = mr.pair_command(target, source)
    assert pair.prefix == target.prefix
    env = pair.env
    target_pass, source_pass = "test-only-target-pass", "test-only-source-pass"
    assert env["RESTIC_PASSWORD"] == target_pass
    assert env["RESTIC_FROM_PASSWORD"] == source_pass
    assert env["RESTIC_FROM_REPOSITORY"] == "rclone:SRC:bucket/root/repos/a"
    assert env["RCLONE_CONFIG_DEST_TYPE"] == "smb"
    assert env["RCLONE_CONFIG_SRC_TYPE"] == "s3"
    s3_secret = "test-only-s3-secret"  # noqa: S105 - fake test value
    assert env["RCLONE_CONFIG_SRC_SECRET_ACCESS_KEY"] == s3_secret
    assert "RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY" not in env
    assert env["RCLONE_CA_CERT"] == "/run/ca-target.pem,/run/ca-source.pem"
    assert set(pair.hidden) >= {"test-only-target-pass", "test-only-source-pass"}
    # No secret on the command line.
    assert not any("test-only" in a for a in pair.prefix)


def _cmd(location: str, ca: str | None) -> mr.Command:
    env = {"PATH": "/bin", "RESTIC_PASSWORD": "test-only-pass", "RCLONE_CONFIG_DEST_TYPE": "s3"}
    if ca:
        env["RCLONE_CA_CERT"] = ca
    return mr.Command("/usr/bin/restic", ["-r", location], env, ["test-only-pass"])


@pytest.mark.parametrize(
    ("target_ca", "source_ca", "expected"),
    [
        # A CA given to rclone replaces the system roots (rclone 1.76.1, checked): the side
        # with public certificates needs the system bundle listed too.
        ("/run/ca-target.pem", None, "/run/ca-target.pem,/etc/example-bundle.pem"),
        (None, "/run/ca-source.pem", "/run/ca-source.pem,/etc/example-bundle.pem"),
        ("/run/ca-target.pem", "/run/ca-source.pem", "/run/ca-target.pem,/run/ca-source.pem"),
        ("/run/ca-same.pem", "/run/ca-same.pem", "/run/ca-same.pem"),
        (None, None, None),
    ],
)
def test_pair_command_trusts_what_each_side_needs(
    monkeypatch: pytest.MonkeyPatch,
    target_ca: str | None,
    source_ca: str | None,
    expected: str | None,
) -> None:
    monkeypatch.setattr(mr, "system_ca_bundle", lambda env=None: "/etc/example-bundle.pem")
    pair = mr.pair_command(
        _cmd("rclone:DEST:b/repos/t", target_ca), _cmd("rclone:DEST:a/repos/s", source_ca)
    )
    assert pair.env.get("RCLONE_CA_CERT") == expected


def test_system_ca_bundle_prefers_the_commands_own(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("not a real bundle\n")
    assert mr.system_ca_bundle({"SSL_CERT_FILE": str(bundle)}) == str(bundle)
    # A missing file is skipped (the next candidate, or none).
    assert mr.system_ca_bundle({"SSL_CERT_FILE": str(tmp_path / "none.pem")}) != str(
        tmp_path / "none.pem"
    )


def _snap(sid: str, tree: str, original: str | None = None) -> dict[str, Any]:
    out = {"id": sid, "tree": tree, "time": "2026-11-02T03:00:00Z"}
    if original:
        out["original"] = original
    return out


def test_mapping_follows_original_tree_and_time() -> None:
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    source = {a: _snap(a, "t1"), b: _snap(b, "t2", original="9" * 64)}
    target = [
        _snap("1" * 64, "t1", original=a),
        # A copy of a copy names the first snapshot (restic 0.20.0).
        _snap("2" * 64, "t2", original="9" * 64),
        _snap("3" * 64, "other", original=a),  # same key, another tree: ignored
    ]
    mapping, missing = build_mapping(source, target, [a, b, c])
    assert mapping == {a: "1" * 64, b: "2" * 64}
    assert missing == [c]
    # Two candidates: no guess.
    twice = [*target, _snap("4" * 64, "t1", original=a)]
    mapping, missing = build_mapping(source, twice, [a])
    assert mapping == {} and missing == [a]


# --- real restic ---------------------------------------------------------------------------


def restic(repo: Path, password: str, *args: str, stdin: bytes | None = None) -> str:
    assert RESTIC is not None
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "RESTIC_PASSWORD": password, "TZ": "UTC"}  # noqa: S108
    proc = subprocess.run(  # noqa: S603 - test helper, fixed program
        [RESTIC, "-r", str(repo), "--no-cache", *args],
        env=env,
        input=stdin,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"restic {args[0]} exited {proc.returncode}: {proc.stderr[-300:]!r}")
    return proc.stdout.decode()


class TwoPasswordAccess:
    """Real restic on local repositories, one password per repository (as the central derives
    them): the pair command must carry both."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, repository_id: UUID) -> Path:
        return self.root / "repos" / str(repository_id)

    @staticmethod
    def password(repository_id: UUID) -> str:
        return f"test-only-repo-pass-{str(repository_id)[-12:]}"

    def command(self, repository_id: UUID) -> mr.Command:
        assert RESTIC is not None
        password = self.password(repository_id)
        env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "RESTIC_PASSWORD": password}  # noqa: S108
        location = str(self.path(repository_id))
        return mr.Command(RESTIC, ["-r", location, "--no-cache"], env, [password])

    @asynccontextmanager
    async def repository(self, repository_id: UUID) -> AsyncIterator[mr.Command]:
        yield self.command(repository_id)

    @asynccontextmanager
    async def catalog(self, destination_id: UUID) -> AsyncIterator[mr.Command]:
        raise AssertionError("not used")
        yield  # pragma: no cover

    @asynccontextmanager
    async def pair(self, source: UUID, target: UUID) -> AsyncIterator[mr.Command]:
        yield mr.pair_command(self.command(target), self.command(source))

    def run(self, repository_id: UUID, *args: str, stdin: bytes | None = None) -> str:
        return restic(self.path(repository_id), self.password(repository_id), *args, stdin=stdin)

    def snapshots(self, repository_id: UUID) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = json.loads(self.run(repository_id, "snapshots", "--json"))
        return out

    def config(self, repository_id: UUID) -> dict[str, Any]:
        out: dict[str, Any] = json.loads(self.run(repository_id, "cat", "config", "--json"))
        return out


class Setup:
    def __init__(self, runtime: MRuntime, access: TwoPasswordAccess) -> None:
        self.runtime = runtime
        self.access = access
        self.stack_id: UUID
        self.node_id: UUID
        self.old_dest: UUID
        self.new_dest: UUID
        self.source: UUID
        self.copies: list[UUID] = []
        self.world: Any = None

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self.runtime.session_factory

    async def target(self) -> Repository | None:
        async with self.sessions() as db:
            return await moves.repository_of(db, self.stack_id, self.new_dest)


async def make_setup(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path, copies: int = 2
) -> Setup:
    access = TwoPasswordAccess(tmp_path)
    world = await make_world(sessions, access)
    s = Setup(world.runtime, access)
    s.world = world
    s.stack_id, s.node_id = world.stack_id, world.node_id
    s.old_dest, s.source = world.destination_id, world.repository_id
    async with sessions() as db:
        new = Destination(name="nas-new", kind="local", params={"path": "/srv/example-new"})
        db.add(new)
        db.add(StackDestination(stack_id=s.stack_id, destination_id=s.old_dest))
        await db.commit()
        s.new_dest = new.id
    access.run(s.source, "init")
    config = access.config(s.source)
    async with sessions() as db:
        repo = await db.get(Repository, s.source)
        assert repo is not None
        repo.restic_id = config["id"]
        await db.commit()
    for n in range(copies):
        at = T0 + timedelta(days=n)
        copy_id, op_id = await add_copy(world, at, data_id=f"{n:064x}")
        tags = [f"fw-stack={s.stack_id}", f"fw-op={op_id}"]
        data = backup(access, s.source, at, os.urandom(3000), [*tags, "fw-kind=data"], s.node_id)
        meta = backup(access, s.source, at, os.urandom(80), [*tags, "fw-kind=meta"], s.node_id)
        async with sessions() as db:
            copy = await db.get(BackupCopy, copy_id)
            assert copy is not None
            copy.data_snapshot_id, copy.meta_snapshot_id = data, meta
            await db.commit()
        s.copies.append(copy_id)
    return s


def backup(
    access: TwoPasswordAccess,
    repository_id: UUID,
    at: datetime,
    content: bytes,
    tags: list[str],
    host: UUID,
) -> str:
    out = access.run(
        repository_id,
        "backup",
        "--stdin",
        "--stdin-filename",
        "data",
        "--json",
        "--host",
        str(host),
        "--time",
        at.strftime("%Y-%m-%d %H:%M:%S"),
        *[a for t in tags for a in ("--tag", t)],
        stdin=content,
    )
    for line in reversed(out.splitlines()):
        if '"summary"' in line:
            return str(json.loads(line)["snapshot_id"])
    raise AssertionError("no snapshot id")


async def op_of(s: Setup, op_id: UUID) -> Operation:
    async with s.sessions() as db:
        op = await db.get(Operation, op_id)
        assert op is not None
        return op


async def steps_of(s: Setup, op_id: UUID) -> dict[str, str]:
    async with s.sessions() as db:
        return {
            r.name: r.state
            for r in await db.scalars(
                select(OperationStep).where(OperationStep.operation_id == op_id)
            )
        }


async def copies_of(s: Setup) -> list[BackupCopy]:
    async with s.sessions() as db:
        return list(await db.scalars(select(BackupCopy).where(BackupCopy.stack_id == s.stack_id)))


async def link_of(s: Setup) -> UUID:
    async with s.sessions() as db:
        link = await db.get(StackDestination, s.stack_id)
        assert link is not None
        return link.destination_id


async def locks_left(s: Setup) -> int:
    async with s.sessions() as db:
        return len(list(await db.scalars(select(ResourceLock))))


@pytest.fixture
async def setup(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> Setup:
    if not RESTIC:
        pytest.skip("restic not available (./dev py-test-restic)")
    return await make_setup(session_factory, tmp_path)


async def moved(s: Setup, svc: DestinationChangeService) -> Operation:
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    await asyncio.wait_for(svc.wait(op_id), 120)
    return await op_of(s, op_id)


@needs_restic
async def test_move_copies_verifies_switches_and_removes_the_old_ones(setup: Setup) -> None:
    s = setup
    before = {c.id: (c.data_snapshot_id, c.meta_snapshot_id) for c in await copies_of(s)}
    # A definition-only copy (owner decision of 11 Dec) keeps its flag on both sides.
    definition_only = min(before)
    async with s.sessions() as db:
        flagged = await db.get(BackupCopy, definition_only)
        assert flagged is not None
        flagged.definition_only = True
        await db.commit()
    old_snaps = {x["id"]: x for x in s.access.snapshots(s.source)}
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    op = await moved(s, svc)
    assert op.status == "succeeded", (op.failure_reason, op.result)
    assert op.warnings is None
    assert await steps_of(s, op.id) == {
        "prepare": "done",
        "copy": "done",
        "verify": "done",
        "switch": "done",
        "cleanup": "done",
    }
    assert op.result is not None and op.result["moved"] == 2
    assert op.result["cleanup"]["forget"] == "done" and op.result["cleanup"]["prune"] == "done"
    target = await s.target()
    assert target is not None and target.status == "ready" and target.restic_id
    # Created with the old repository's chunker parameters.
    assert (
        s.access.config(target.id)["chunker_polynomial"]
        == s.access.config(s.source)["chunker_polynomial"]
    )
    assert await link_of(s) == s.new_dest
    new_snaps = {x["id"]: x for x in s.access.snapshots(target.id)}
    rows = await copies_of(s)
    live = {c.id: c for c in rows if c.status == "ok"}
    assert set(live) == set(before)  # same copy ids: pins, retention, restores keep them
    for copy_id, (data, meta) in before.items():
        copy = live[copy_id]
        assert copy.repository_id == target.id
        assert copy.data_snapshot_id in new_snaps and copy.meta_snapshot_id in new_snaps
        assert new_snaps[copy.data_snapshot_id]["original"] == data
        assert new_snaps[copy.data_snapshot_id]["tree"] == old_snaps[data]["tree"]
        assert new_snaps[copy.meta_snapshot_id]["original"] == meta
    # The old snapshot ids stay in the catalog on the old repository (forgotten, warning).
    leftovers = [c for c in rows if c.repository_id == s.source]
    assert len(leftovers) == 2
    assert all(c.status == "forgotten" and c.warnings == ["moved"] for c in leftovers)
    assert {(c.data_snapshot_id, c.meta_snapshot_id) for c in leftovers} == set(before.values())
    assert [c.id for c in live.values() if c.definition_only] == [definition_only]
    left = [(c.data_snapshot_id, c.meta_snapshot_id) for c in leftovers if c.definition_only]
    assert left == [before[definition_only]]
    assert s.access.snapshots(s.source) == []
    assert await locks_left(s) == 0
    assert not LOCKS.in_maintenance(s.source) and not LOCKS.in_maintenance(target.id)
    async with s.sessions() as db:
        actions = [a.action for a in await db.scalars(select(AuditEntry))]
    assert "stack.destination.moved" in actions and "stack.destination.change" in actions


@needs_restic
async def test_move_of_real_empty_definition_only_snapshots(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Definition-only copies (owner decision of 11 Dec) as the central writes them
    (:func:`metadata.write_empty_data`: an empty tree) next to a copy with data: moved with
    ``restic copy``, verified by the move's ``check --read-data``, and readable there."""
    from types import SimpleNamespace

    from ferryway_central.backup import metadata
    from ferryway_central.restic import ResticProcess

    assert RESTIC is not None
    s = await make_setup(session_factory, tmp_path, copies=1)
    password = s.access.password(s.source)
    process = ResticProcess(
        str(s.access.path(s.source)),
        {"RESTIC_PASSWORD": password},
        program=RESTIC,
        extra_args=("--no-cache",),
    )

    class Storage:
        def restic(self, repository_id: UUID) -> ResticProcess:
            assert repository_id == s.source
            return process

    tree = tmp_path / "metadata"
    central: Any = SimpleNamespace(
        backup_storage=Storage(), settings=SimpleNamespace(metadata_dir=tree)
    )
    empty: dict[UUID, tuple[str, str]] = {}
    for n in (1, 2):
        at = T0 + timedelta(days=n)
        copy_id, op_id = await add_copy(s.world, at, data_id=f"{n:064x}")
        summary = await metadata.write_empty_data(
            central, s.source, host=str(s.node_id), stack_id=s.stack_id, op_tag=str(op_id)
        )
        tags = [f"fw-stack={s.stack_id}", f"fw-op={op_id}", "fw-kind=meta"]
        meta = backup(s.access, s.source, at, os.urandom(80), tags, s.node_id)
        data = str(summary["snapshot_id"])
        async with s.sessions() as db:
            copy = await db.get(BackupCopy, copy_id)
            assert copy is not None
            copy.data_snapshot_id, copy.meta_snapshot_id = data, meta
            copy.definition_only = True
            await db.commit()
        empty[copy_id] = (data, meta)
    old_snaps = {x["id"]: x for x in s.access.snapshots(s.source)}
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    op = await moved(s, svc)
    assert op.status == "succeeded", (op.failure_reason, op.result)
    assert await steps_of(s, op.id) == dict.fromkeys(
        ("prepare", "copy", "verify", "switch", "cleanup"), "done"
    )
    assert op.result is not None and op.result["moved"] == 3
    target = await s.target()
    assert target is not None and target.status == "ready"
    new_snaps = {x["id"]: x for x in s.access.snapshots(target.id)}
    live = {c.id: c for c in await copies_of(s) if c.status == "ok"}
    for copy_id, (data, meta) in empty.items():
        copy = live[copy_id]
        assert copy.definition_only and copy.repository_id == target.id
        moved_data = new_snaps[copy.data_snapshot_id]
        assert moved_data["original"] == data and moved_data["tree"] == old_snaps[data]["tree"]
        assert new_snaps[copy.meta_snapshot_id]["original"] == meta
        # Still empty there: directories only.
        listing = s.access.run(target.id, "ls", "--json", copy.data_snapshot_id)
        lines = [json.loads(line) for line in listing.splitlines() if line.strip()]
        nodes = [x for x in lines if "node" in (x.get("struct_type"), x.get("message_type"))]
        assert nodes and all(n.get("type") == "dir" for n in nodes)
    # The whole new repository reads back.
    s.access.run(target.id, "check", "--read-data")
    assert s.access.snapshots(s.source) == []
    assert await locks_left(s) == 0


@needs_restic
async def test_a_second_move_follows_the_first_original(setup: Setup) -> None:
    """Moving back and forth: the copies of copies keep naming the first snapshot."""
    s = setup
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    assert (await moved(s, svc)).status == "succeeded"
    target = await s.target()
    assert target is not None
    op_id = await svc.request_move(s.stack_id, s.old_dest, requested_by="test")
    await asyncio.wait_for(svc.wait(op_id), 120)
    op = await op_of(s, op_id)
    assert op.status == "succeeded", (op.failure_reason, op.result)
    assert await link_of(s) == s.old_dest
    back = {x["id"] for x in s.access.snapshots(s.source)}
    live = [c for c in await copies_of(s) if c.status == "ok"]
    assert len(live) == 2 and all(c.repository_id == s.source for c in live)
    assert all(c.data_snapshot_id in back for c in live)
    assert s.access.snapshots(target.id) == []


@needs_restic
async def test_kept_copies_join_the_copies_already_on_the_newer_destination(
    setup: Setup,
) -> None:
    """The way to empty a destination that kept copies (manual, Destinations): with the stack
    switched back to it ("keep"), a move to the newer destination adds its copies to the ones
    already there; the old repository is left empty."""
    s = setup
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    assert (await moved(s, svc)).status == "succeeded"
    target = await s.target()
    assert target is not None
    already = {c.id for c in await copies_of(s) if c.status == "ok"}
    assert len(already) == 2
    # Switched back with "keep", then one more backup on the old destination.
    async with s.sessions() as db:
        link = await db.get(StackDestination, s.stack_id)
        assert link is not None
        link.destination_id = s.old_dest
        await db.commit()
    at = T0 + timedelta(days=5)
    copy_id, op_id = await add_copy(s.world, at, data_id=f"{9:064x}", repository_id=s.source)
    tags = [f"fw-stack={s.stack_id}", f"fw-op={op_id}"]
    data = backup(s.access, s.source, at, os.urandom(3000), [*tags, "fw-kind=data"], s.node_id)
    meta = backup(s.access, s.source, at, os.urandom(80), [*tags, "fw-kind=meta"], s.node_id)
    async with s.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        copy.data_snapshot_id, copy.meta_snapshot_id = data, meta
        await db.commit()
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    await asyncio.wait_for(svc.wait(op_id), 120)
    op = await op_of(s, op_id)
    assert op.status == "succeeded", (op.failure_reason, op.result)
    assert await link_of(s) == s.new_dest
    live = [c for c in await copies_of(s) if c.status == "ok"]
    assert {c.id for c in live} == already | {copy_id}
    assert all(c.repository_id == target.id for c in live)
    on_target = {x["id"] for x in s.access.snapshots(target.id)}
    assert len(on_target) == 6
    assert all({c.data_snapshot_id, c.meta_snapshot_id} <= on_target for c in live)
    assert s.access.snapshots(s.source) == []
    assert await locks_left(s) == 0


class Gate:
    """Stops the operation after a chosen restic command has ended (wraps
    ``run_with_unlock``); :class:`HangingRestic` stops one while it runs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, after: str) -> None:
        self.after = after
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        real = moves.st.run_with_unlock

        async def wrapped(runtime: Any, cmd: mr.Command, target: str, *args: str, **kw: Any) -> Any:
            result = await real(runtime, cmd, target, *args, **kw)
            if args and args[0] == self.after and not self.release.is_set():
                self.reached.set()
                await self.release.wait()
            return result

        monkeypatch.setattr(moves.st, "run_with_unlock", wrapped)


@needs_restic
async def test_cancel_after_the_copy_undoes_the_new_side(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup
    gate = Gate(monkeypatch, "copy")
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    before = {(c.id, c.data_snapshot_id) for c in await copies_of(s)}
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    await asyncio.wait_for(gate.reached.wait(), 60)
    target = await s.target()
    assert target is not None and len(s.access.snapshots(target.id)) == 4
    assert await svc.cancel(op_id) == "running"
    gate.release.set()
    await asyncio.wait_for(svc.wait(op_id), 60)
    op = await op_of(s, op_id)
    assert op.status == "cancelled"
    # Nothing changed on the old side; the copied snapshots left the new repository.
    assert {(c.id, c.data_snapshot_id) for c in await copies_of(s)} == before
    assert await link_of(s) == s.old_dest
    assert len(s.access.snapshots(s.source)) == 4
    assert s.access.snapshots(target.id) == []
    assert await locks_left(s) == 0
    # A new attempt works (the snapshots are copied again).
    gate.release.set()
    assert (await moved(s, svc)).status == "succeeded"


@needs_restic
async def test_cancel_after_the_switch_is_refused(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup
    gate = Gate(monkeypatch, "forget")
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    await asyncio.wait_for(gate.reached.wait(), 60)
    with pytest.raises(DestinationError) as err:
        await svc.cancel(op_id)
    assert err.value.code == "too_late"
    gate.release.set()
    await asyncio.wait_for(svc.wait(op_id), 60)
    assert (await op_of(s, op_id)).status == "succeeded"


@needs_restic
async def test_a_failed_check_of_the_copies_keeps_the_old_side(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup
    real = moves.st.run_with_unlock

    async def corrupt_then_run(
        runtime: Any, cmd: mr.Command, target: str, *args: str, **kw: Any
    ) -> Any:
        if args and args[0] == "check":
            repo = await s.target()
            assert repo is not None
            for pack in (s.access.path(repo.id) / "data").rglob("*"):
                if pack.is_file():
                    data = bytearray(pack.read_bytes())
                    data[len(data) // 2] ^= 0xFF
                    pack.chmod(0o600)
                    pack.write_bytes(bytes(data))
        return await real(runtime, cmd, target, *args, **kw)

    monkeypatch.setattr(moves.st, "run_with_unlock", corrupt_then_run)
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    op = await moved(s, svc)
    assert op.status == "failed" and op.failure_reason == "verify_failed"
    assert (await steps_of(s, op.id))["verify"] == "failed"
    assert await link_of(s) == s.old_dest
    assert all(c.repository_id == s.source for c in await copies_of(s))
    assert len(s.access.snapshots(s.source)) == 4
    target = await s.target()
    assert target is not None and target.status == "check_failed"
    assert await locks_left(s) == 0


@needs_restic
async def test_a_restart_continues_before_and_after_the_switch(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopped after the copy ended (before the switch) and after the switch; a stop while a
    copy runs: :func:`test_a_restart_during_a_running_copy_resumes_it`."""
    s = setup
    for stop_after in ("copy", "forget"):
        gate = Gate(monkeypatch, stop_after)
        svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
        op_id = await svc.request_move(
            s.stack_id, s.old_dest if stop_after == "forget" else s.new_dest, requested_by="test"
        )
        await asyncio.wait_for(gate.reached.wait(), 60)
        await svc.close()  # the central stops; the operation stays open with its lock rows
        assert (await op_of(s, op_id)).status == "running"
        assert await locks_left(s) == 2
        for repo in (s.source, (await s.target()).id):  # type: ignore[union-attr]
            LOCKS.release(repo)  # a new process: no in-memory mark
        gate.release.set()
        again = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
        assert await again.recover() == 1
        assert LOCKS.in_maintenance(s.source)
        await again.start()
        await asyncio.wait_for(again.wait(op_id), 120)
        op = await op_of(s, op_id)
        assert op.status == "succeeded", (stop_after, op.failure_reason, op.result)
        assert await locks_left(s) == 0
    # Moved there and back: every copy is on the old destination again, once.
    live = [c for c in await copies_of(s) if c.status == "ok"]
    assert len(live) == 2 and {c.repository_id for c in live} == {s.source}
    listed = {x["id"] for x in s.access.snapshots(s.source)}
    assert {c.data_snapshot_id for c in live} <= listed and len(listed) == 4


@needs_restic
async def test_refusals(setup: Setup) -> None:
    s = setup
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]

    async def code(**kw: Any) -> str:
        with pytest.raises(DestinationError) as err:
            await svc.request_move(
                kw.get("stack", s.stack_id), kw.get("dest", s.new_dest), requested_by="test"
            )
        return err.value.code

    assert await code(dest=s.old_dest) == "same_destination"
    # A backup holds its shared row on the old repository.
    async with s.sessions() as db:
        backup_op = Operation(
            type="backup",
            node_id=s.node_id,
            stack_id=s.stack_id,
            status="running",
            requested_by="system",
            deadline_at=T0,
            repository_id=s.source,
        )
        db.add(backup_op)
        await db.flush()
        db.add(
            ResourceLock(
                resource_type=LockResource.REPOSITORY.value,
                resource_id=s.source,
                operation_id=backup_op.id,
                mode=LockMode.SHARED.value,
            )
        )
        await db.commit()
    assert await code() == "repository_busy"
    async with s.sessions() as db:
        assert not list(
            await db.scalars(select(Operation).where(Operation.type == moves.TYPE_CHANGE))
        )
        await db.delete(await db.get(Operation, backup_op.id))
        await db.commit()
    # The refused request took the new repository row it created with it.
    assert await s.target() is None
    # Maintenance runs on the new repository (in-memory mark): a row that was there before the
    # request, so it stays after the refusal.
    target = await repositories.repository_row(s.runtime, s.stack_id, s.new_dest)  # type: ignore[arg-type]
    LOCKS.mark(target.id)
    try:
        assert await code() == "repository_busy"
    finally:
        LOCKS.release(target.id)
    kept = await s.target()
    assert kept is not None and kept.id == target.id
    # A round runs.
    rounds = Rounds()
    rounds.running = True
    s.runtime.rounds_gate = rounds
    assert await code() == "rounds_running"
    rounds.running = False
    # A started restore uses one of the copies.

    class InUse:
        async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
            return {s.copies[0]}

    s.runtime.copies_in_use = InUse()
    assert await code() == "copy_in_use"


@needs_restic
async def test_restore_drafts_follow_their_copy(setup: Setup) -> None:
    s = setup
    copy_id = s.copies[0]
    async with s.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        draft = Restore(
            state="draft",
            mode="new_volumes",
            stack_id=s.stack_id,
            copy_id=copy_id,
            repository_id=s.source,
            data_snapshot_id=copy.data_snapshot_id,
            meta_snapshot_id=copy.meta_snapshot_id,
            source_node_id=s.node_id,
            target_node_id=s.node_id,
            created_by="test",
            expires_at=T0 + timedelta(days=1),
            items=[],
            accepted_warnings=[],
            expected_key="compose:example",
            result={},
        )
        db.add(draft)
        await db.commit()
        draft_id = draft.id
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    assert (await moved(s, svc)).status == "succeeded"
    async with s.sessions() as db:
        r = await db.get(Restore, draft_id)
        copy = await db.get(BackupCopy, copy_id)
        assert r is not None and copy is not None
        assert (r.repository_id, r.data_snapshot_id, r.meta_snapshot_id) == (
            copy.repository_id,
            copy.data_snapshot_id,
            copy.meta_snapshot_id,
        )
        assert r.repository_id != s.source


# --- recovery hold, lock leaks, races (no restic needed) ------------------------------------


class Held:
    """The recovery hold hook of a central rebuilt from the catalog."""

    def __init__(self, on: bool = True) -> None:
        self.on = on

    async def held(self, db: AsyncSession) -> bool:
        return self.on

    async def cutoff(self, db: AsyncSession) -> datetime | None:
        return datetime.max.replace(tzinfo=UTC) if self.on else None


class NoRestic:
    """Any restic command fails the test: the code under test must not touch a repository."""

    @asynccontextmanager
    async def repository(self, repository_id: UUID) -> AsyncIterator[mr.Command]:
        raise AssertionError("no restic command expected")
        yield  # pragma: no cover

    @asynccontextmanager
    async def catalog(self, destination_id: UUID) -> AsyncIterator[mr.Command]:
        raise AssertionError("no restic command expected")
        yield  # pragma: no cover

    @asynccontextmanager
    async def pair(self, source: UUID, target: UUID) -> AsyncIterator[mr.Command]:
        raise AssertionError("no restic command expected")
        yield  # pragma: no cover


@dataclass
class Open:
    runtime: MRuntime
    stack_id: UUID
    source: UUID
    target: UUID
    old_dest: UUID
    new_dest: UUID
    copy_id: UUID


async def open_world(sessions: async_sessionmaker[AsyncSession]) -> Open:
    """A stack with one copy on its destination, a second destination with an empty repository
    row, and no restic behind them."""
    world = await make_world(sessions, NoRestic())
    copy_id, _ = await add_copy(world, T0, data_id="a" * 64, meta_id="b" * 64)
    async with sessions() as db:
        new = Destination(name="nas-new", kind="local", params={"path": "/srv/example-new"})
        db.add(new)
        db.add(StackDestination(stack_id=world.stack_id, destination_id=world.destination_id))
        await db.flush()
        target = Repository(stack_id=world.stack_id, destination_id=new.id, status="ready")
        target.path = f"repos/{target.id}"
        db.add(target)
        await db.commit()
        return Open(
            world.runtime, world.stack_id, world.repository_id, target.id,
            world.destination_id, new.id, copy_id,
        )  # fmt: skip


async def open_change_row(w: Open, status: str = "running", rows: int = 2) -> UUID:
    """A destination change as a previous run (or the old central) left it."""
    async with w.runtime.session_factory() as db:
        op = Operation(
            type=moves.TYPE_CHANGE,
            node_id=None,
            stack_id=w.stack_id,
            status=status,
            requested_by="test",
            params={
                "mode": "move",
                "from_destination_id": str(w.old_dest),
                "to_destination_id": str(w.new_dest),
                "source_repository_id": str(w.source),
                "target_repository_id": str(w.target),
            },
            deadline_at=T0 + timedelta(days=7),
            repository_id=w.source,
            created_at=T0,
        )
        db.add(op)
        await db.flush()
        for name, position in moves.STEPS:
            db.add(
                OperationStep(
                    operation_id=op.id,
                    name=name,
                    position=position,
                    state="done" if name == "prepare" else "pending",
                )
            )
        for repository_id in [w.source, w.target][:rows]:
            db.add(
                ResourceLock(
                    resource_type=LockResource.REPOSITORY.value,
                    resource_id=repository_id,
                    operation_id=op.id,
                    mode=LockMode.EXCLUSIVE.value,
                )
            )
        await db.commit()
        return op.id


async def _op(w: Open, op_id: UUID) -> Operation:
    async with w.runtime.session_factory() as db:
        op = await db.get(Operation, op_id)
        assert op is not None
        return op


async def _rows(w: Open) -> int:
    async with w.runtime.session_factory() as db:
        return len(list(await db.scalars(select(ResourceLock))))


@pytest.fixture
async def w(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[Open]:
    world = await open_world(session_factory)
    yield world
    for repository_id in (world.source, world.target):
        LOCKS.release(repository_id)


async def test_a_held_central_closes_the_catalogs_changes_and_never_resumes_them(
    w: Open,
) -> None:
    """Owner decision of 11 Dec (recovery hold): a change open in the restored catalog is the old
    central's. It ends failed ``recovery_hold`` with no restic command on either side (the old
    central may have finished it: undoing the new side would forget the only copies left),
    and its lock rows go."""
    op_id = await open_change_row(w)
    w.runtime.recovery_hold = Held()
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    assert await svc.recover() == 0
    await svc.start()
    op = await _op(w, op_id)
    assert op.status == "failed" and op.failure_reason == "recovery_hold"
    assert op.finished_at is not None
    assert await _rows(w) == 0
    assert not LOCKS.in_maintenance(w.source) and not LOCKS.in_maintenance(w.target)
    async with w.runtime.session_factory() as db:
        steps = {
            r.name: r.state
            for r in await db.scalars(
                select(OperationStep).where(OperationStep.operation_id == op_id)
            )
        }
        actions = [a.action for a in await db.scalars(select(AuditEntry))]
    assert steps["prepare"] == "done" and steps["copy"] == "skipped"
    assert "stack.destination.change" in actions
    # A new move is refused while held (before any operation or lock is created).
    with pytest.raises(DestinationError) as err:
        await svc.request_move(w.stack_id, w.new_dest, requested_by="test")
    assert err.value.code == "recovery_hold"
    assert await _rows(w) == 0


async def test_the_catalog_restore_closes_open_changes_at_once(w: Open) -> None:
    """Right after a restore from the catalog (no restart): the service of the running central
    never marked these repositories, so only the rows go."""
    op_id = await open_change_row(w)
    done = await open_change_row(w, status="succeeded", rows=0)
    closed, freed = await moves.close_inherited(w.runtime.session_factory)
    assert closed == 1 and freed == {w.source, w.target}
    assert (await _op(w, op_id)).failure_reason == "recovery_hold"
    assert (await _op(w, done)).status == "succeeded"
    assert await _rows(w) == 0


async def test_a_hold_set_before_the_runners_start_closes_the_change(w: Open) -> None:
    op_id = await open_change_row(w)
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    assert await svc.recover() == 1
    assert LOCKS.in_maintenance(w.source) and LOCKS.in_maintenance(w.target)
    w.runtime.recovery_hold = Held()
    await svc.start()
    assert (await _op(w, op_id)).failure_reason == "recovery_hold"
    assert not LOCKS.in_maintenance(w.source) and not LOCKS.in_maintenance(w.target)
    assert await _rows(w) == 0


async def test_recover_fails_cut_short_requests_and_frees_rows_of_finished_changes(
    w: Open,
) -> None:
    # Both rows taken, the step-up code never spent (stopped before on_created): not resumed.
    pending = await open_change_row(w, status="pending")
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    assert await svc.recover() == 0
    op = await _op(w, pending)
    assert op.status == "failed" and op.failure_reason == "interrupted"
    assert await _rows(w) == 0
    assert not LOCKS.in_maintenance(w.source)
    # Stopped between the final state and the release: the rows of a finished change go.
    done = await open_change_row(w, status="succeeded")
    assert await _rows(w) == 2
    assert await DestinationChangeService(w.runtime).recover() == 0  # type: ignore[arg-type]
    assert await _rows(w) == 0
    assert (await _op(w, done)).status == "succeeded"


async def test_an_error_while_taking_the_locks_leaves_nothing_held(
    w: Open, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not only "busy": a database error on the second repository gives back the first one and
    removes the operation; the step-up code is never spent."""
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    real = svc._take_row
    second = sorted([w.source, w.target], key=str)[1]

    async def flaky(op_id: UUID, repository_id: UUID) -> None:
        if repository_id == second:
            raise OperationalError("SELECT 1", {}, Exception("lock timeout"))
        await real(op_id, repository_id)

    monkeypatch.setattr(svc, "_take_row", flaky)
    spent: list[bool] = []

    async def spend(db: AsyncSession) -> None:
        spent.append(True)

    with pytest.raises(OperationalError):
        await svc.request_move(w.stack_id, w.new_dest, requested_by="test", on_created=spend)
    assert spent == []
    assert await _rows(w) == 0
    assert not LOCKS.in_maintenance(w.source) and not LOCKS.in_maintenance(w.target)
    async with w.runtime.session_factory() as db:
        assert await moves.open_change(db, w.stack_id) is None
        assert not list(await db.scalars(select(OperationStep)))


async def test_busy_refusal_keeps_the_code_and_a_refused_code_frees_the_locks(
    w: Open, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    spent: list[bool] = []

    async def spend(db: AsyncSession) -> None:
        spent.append(True)

    LOCKS.mark(w.target)  # maintenance runs on the new repository
    try:
        with pytest.raises(DestinationError) as err:
            await svc.request_move(w.stack_id, w.new_dest, requested_by="test", on_created=spend)
        assert err.value.code == "repository_busy"
    finally:
        LOCKS.release(w.target)
    assert spent == []  # the code is still valid for the next attempt
    assert await _rows(w) == 0

    class CodeRejected(Exception):
        pass

    async def rejected(db: AsyncSession) -> None:
        raise CodeRejected

    monkeypatch.setattr(svc, "_spawn", lambda op_id, resumed=False: None)
    with pytest.raises(CodeRejected):
        await svc.request_move(w.stack_id, w.new_dest, requested_by="test", on_created=rejected)
    assert await _rows(w) == 0
    assert not LOCKS.in_maintenance(w.source) and not LOCKS.in_maintenance(w.target)
    async with w.runtime.session_factory() as db:
        assert await moves.open_change(db, w.stack_id) is None


async def test_a_refused_move_removes_the_target_repository_row_it_created(
    w: Open, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the request created goes with the refusal (it would block edits of the new
    destination's folder); a row that was there before stays."""
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]

    async def targets() -> list[UUID]:
        async with w.runtime.session_factory() as db:
            return list(
                await db.scalars(
                    select(Repository.id).where(
                        Repository.stack_id == w.stack_id, Repository.destination_id == w.new_dest
                    )
                )
            )

    async def refused_busy() -> None:
        LOCKS.mark(w.source)  # maintenance runs on the old repository
        try:
            with pytest.raises(DestinationError) as err:
                await svc.request_move(w.stack_id, w.new_dest, requested_by="test")
            assert err.value.code == "repository_busy"
        finally:
            LOCKS.release(w.source)

    await refused_busy()
    assert await targets() == [w.target]

    async with w.runtime.session_factory() as db:
        await db.execute(delete(Repository).where(Repository.id == w.target))
        await db.commit()
    await refused_busy()
    assert await targets() == []

    class CodeRejected(Exception):
        pass

    async def rejected(db: AsyncSession) -> None:
        raise CodeRejected

    monkeypatch.setattr(svc, "_spawn", lambda op_id, resumed=False: None)
    with pytest.raises(CodeRejected):
        await svc.request_move(w.stack_id, w.new_dest, requested_by="test", on_created=rejected)
    assert await targets() == []
    assert await _rows(w) == 0


async def test_a_withdrawn_request_leaves_the_row_of_another_open_change(w: Open) -> None:
    """Two requests may both create (or find) the same new row before either locks it: the
    refused one never removes the row another open change uses as its target."""
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    other = await open_change_row(w, status="pending", rows=0)

    async def present() -> bool:
        async with w.runtime.session_factory() as db:
            return await db.get(Repository, w.target) is not None

    await svc._withdraw(uuid4(), w.target)
    assert await present()
    async with w.runtime.session_factory() as db:
        op = await db.get(Operation, other)
        assert op is not None
        op.status = "failed"  # that change has ended
        await db.commit()
    await svc._withdraw(uuid4(), w.target)
    assert not await present()


async def test_the_final_state_removes_the_lock_rows(w: Open) -> None:
    """The rows go in the transaction of the final state, not in a later one."""
    op_id = await open_change_row(w)
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    await svc._end(op_id, moves.OperationStatus.FAILED, "copy_failed")
    assert await _rows(w) == 0
    assert (await _op(w, op_id)).status == "failed"


async def test_a_backup_in_flight_is_seen(w: Open) -> None:
    async with w.runtime.session_factory() as db:
        assert not await moves.backup_in_flight(db, w.stack_id, w.source)
        db.add(
            Operation(
                type="backup",
                node_id=None,
                stack_id=w.stack_id,
                status="sent",
                requested_by="system",
                deadline_at=T0,
                repository_id=w.source,
            )
        )
        await db.commit()
        assert await moves.backup_in_flight(db, w.stack_id, w.source)
        assert not await moves.backup_in_flight(db, w.stack_id, w.target)


async def test_a_move_waits_for_a_backup_bound_to_the_old_repository(w: Open) -> None:
    """A definition-only copy (owner decision of 11 Dec) is written by the central while its
    operation stays pending; after a restart it stays pending with its snapshot already in the
    old repository. A move then would leave that snapshot behind with no copy row."""
    async with w.runtime.session_factory() as db:
        db.add(
            Operation(
                type="backup",
                node_id=None,
                stack_id=w.stack_id,
                status="pending",
                requested_by="system",
                deadline_at=T0,
                repository_id=w.source,
            )
        )
        await db.commit()
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    with pytest.raises(DestinationError) as err:
        await svc.request_move(w.stack_id, w.new_dest, requested_by="test")
    assert err.value.code == "backup_in_progress"
    assert await _rows(w) == 0
    async with w.runtime.session_factory() as db:
        assert await moves.open_change(db, w.stack_id) is None


@pytest.mark.parametrize("when", ["before", "after"])
async def test_a_move_racing_the_delete_of_its_destination_is_refused(
    w: Open, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """The new destination is deleted (with its empty repository row) after the request's
    checks and before its operation exists: before the target row is looked up (the insert
    hits the foreign key) or right after. A 409 refusal, nothing left behind."""
    real = repositories.repository_row

    async def delete_destination() -> None:
        async with w.runtime.session_factory() as db:
            await db.delete(await db.get(Repository, w.target))
            await db.flush()
            await db.delete(await db.get(Destination, w.new_dest))
            await db.commit()

    async def racing(runtime: Any, stack_id: UUID, destination_id: UUID) -> Repository:
        if when == "before":
            await delete_destination()
        row = await real(runtime, stack_id, destination_id)
        if when == "after":
            await delete_destination()
        return row

    monkeypatch.setattr(repositories, "repository_row", racing)
    svc = DestinationChangeService(w.runtime)  # type: ignore[arg-type]
    if when == "before":  # refused by the foreign key already, not by the later re-check

        async def unreachable(*_args: Any) -> None:
            raise AssertionError("the insert should have been refused")

        monkeypatch.setattr(svc, "_target_still_there", unreachable)
    with pytest.raises(DestinationError) as err:
        await svc.request_move(w.stack_id, w.new_dest, requested_by="test")
    assert err.value.code == "destination_removed" and err.value.status == 409
    assert await _rows(w) == 0
    async with w.runtime.session_factory() as db:
        assert await moves.open_change(db, w.stack_id) is None
        changes = await db.scalars(select(Operation).where(Operation.type == moves.TYPE_CHANGE))
        assert list(changes) == []
    assert not LOCKS.in_maintenance(w.source) and not LOCKS.in_maintenance(w.target)


# --- with real restic: a racing link change, unusable destinations, a running copy stopped --


@needs_restic
async def test_a_link_changed_meanwhile_is_never_overwritten(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A "keep" change that raced the move's request (both checked before either was
    visible): the switch finds the link no longer on the old destination and gives up."""
    s = setup
    gate = Gate(monkeypatch, "check")
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    await asyncio.wait_for(gate.reached.wait(), 60)
    async with s.sessions() as db:
        third = Destination(name="nas-third", kind="local", params={"path": "/srv/example-3"})
        db.add(third)
        await db.flush()
        link = await db.get(StackDestination, s.stack_id)
        assert link is not None
        link.destination_id = third.id
        await db.commit()
        third_id = third.id
    gate.release.set()
    await asyncio.wait_for(svc.wait(op_id), 60)
    op = await op_of(s, op_id)
    assert op.status == "failed" and op.failure_reason == "link_changed"
    assert (await steps_of(s, op_id))["switch"] == "failed"
    assert await link_of(s) == third_id
    assert all(c.repository_id == s.source for c in await copies_of(s))
    target = await s.target()
    assert target is not None and s.access.snapshots(target.id) == []
    assert await locks_left(s) == 0


class Unusable(TwoPasswordAccess):
    """One repository cannot be opened (its destination disabled, its rclone process down)."""

    def __init__(self, root: Path, broken: UUID) -> None:
        super().__init__(root)
        self.broken = broken

    @asynccontextmanager
    async def repository(self, repository_id: UUID) -> AsyncIterator[mr.Command]:
        if repository_id == self.broken:
            raise mr.AccessError("the destination is disabled", code="destination_disabled")
        yield self.command(repository_id)

    @asynccontextmanager
    async def pair(self, source: UUID, target: UUID) -> AsyncIterator[mr.Command]:
        if self.broken in (source, target):
            raise mr.AccessError("the destination is disabled", code="destination_disabled")
        yield mr.pair_command(self.command(target), self.command(source))


@needs_restic
@pytest.mark.parametrize("side", ["source", "target"])
async def test_an_unusable_destination_names_its_side(setup: Setup, side: str) -> None:
    s = setup
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    if side == "target":
        row = await repositories.repository_row(s.runtime, s.stack_id, s.new_dest)  # type: ignore[arg-type]
        broken = row.id
    else:
        broken = s.source
    s.runtime.maintenance_access = Unusable(s.access.root, broken)
    op = await moved(s, svc)
    assert op.status == "failed" and op.failure_reason == f"{side}_unreachable", op.failure_reason
    # Prepare creates the new repository with the old one's parameters: a command on both.
    assert (await steps_of(s, op.id))["prepare"] == "failed"
    assert await link_of(s) == s.old_dest
    assert await locks_left(s) == 0


HANGING_RESTIC = """#!/bin/sh
# restic, except that the {hang_at}th "copy" hangs until killed (no file "nohang").
for a in "$@"; do
  if [ "$a" = copy ]; then
    n=$(cat "{dir}/count" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "{dir}/count"
    if [ "$n" = "{hang_at}" ] && [ ! -f "{dir}/nohang" ]; then
      echo $$ > "{dir}/pid"
      exec sleep 600
    fi
  fi
done
exec "{restic}" "$@"
"""


class HangingRestic(TwoPasswordAccess):
    """Real restic, one snapshot per ``copy`` call (``COPY_BATCH`` 1), the second call hangs
    while it runs: a cancel or a stop must kill it, and what was copied before stays."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.dir = root / "hang"
        self.dir.mkdir()
        script = root / "restic-hang.sh"
        script.write_text(
            HANGING_RESTIC.format(hang_at=2, dir=self.dir, restic=RESTIC), encoding="utf-8"
        )
        script.chmod(0o755)
        self.script = str(script)

    def command(self, repository_id: UUID) -> mr.Command:
        cmd = super().command(repository_id)
        return mr.Command(self.script, cmd.prefix, cmd.env, cmd.hidden)

    async def hanging(self) -> int:
        pid_file = self.dir / "pid"
        while not pid_file.exists() or not pid_file.read_text().strip():
            await asyncio.sleep(0.05)
        return int(pid_file.read_text())

    def stop_hanging(self) -> None:
        (self.dir / "nohang").touch()


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # A zombie not reaped yet counts as gone.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
    except OSError:
        return True


async def _gone(pid: int) -> bool:
    for _ in range(100):
        if gone(pid):
            return True
        await asyncio.sleep(0.05)
    return False


@needs_restic
async def test_cancel_during_a_running_copy_kills_it_and_undoes_the_new_side(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup
    monkeypatch.setattr(moves, "COPY_BATCH", 1)
    access = HangingRestic(s.access.root)
    s.runtime.maintenance_access = access
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    before = {(c.id, c.data_snapshot_id) for c in await copies_of(s)}
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    pid = await asyncio.wait_for(access.hanging(), 60)
    target = await s.target()
    assert target is not None and len(s.access.snapshots(target.id)) == 1  # the first call's
    assert await svc.cancel(op_id) == "running"
    await asyncio.wait_for(svc.wait(op_id), 60)
    assert await _gone(pid), "the running copy was not killed"
    op = await op_of(s, op_id)
    assert op.status == "cancelled"
    assert {(c.id, c.data_snapshot_id) for c in await copies_of(s)} == before
    assert await link_of(s) == s.old_dest
    assert len(s.access.snapshots(s.source)) == 4
    assert s.access.snapshots(target.id) == []
    assert await locks_left(s) == 0


@needs_restic
async def test_a_restart_during_a_running_copy_resumes_it(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup
    monkeypatch.setattr(moves, "COPY_BATCH", 1)
    access = HangingRestic(s.access.root)
    s.runtime.maintenance_access = access
    svc = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    op_id = await svc.request_move(s.stack_id, s.new_dest, requested_by="test")
    pid = await asyncio.wait_for(access.hanging(), 60)
    target = await s.target()
    assert target is not None
    await svc.close()  # the central stops while restic copies
    assert await _gone(pid), "the running copy was not killed"
    assert (await op_of(s, op_id)).status == "running"
    assert await locks_left(s) == 2
    assert len(s.access.snapshots(target.id)) == 1
    for repo in (s.source, target.id):
        LOCKS.release(repo)  # a new process: no in-memory mark
    access.stop_hanging()
    again = DestinationChangeService(s.runtime)  # type: ignore[arg-type]
    assert await again.recover() == 1
    await again.start()
    await asyncio.wait_for(again.wait(op_id), 120)
    op = await op_of(s, op_id)
    assert op.status == "succeeded", (op.failure_reason, op.result)
    # The snapshot copied before the stop was not copied twice: one copy each, all mapped.
    copied = s.access.snapshots(target.id)
    assert len(copied) == 4 and len({x["original"] for x in copied}) == 4
    live = [c for c in await copies_of(s) if c.status == "ok"]
    assert len(live) == 2 and all(c.repository_id == target.id for c in live)
    assert {c.data_snapshot_id for c in live} <= {x["id"] for x in copied}
    assert s.access.snapshots(s.source) == []
    assert await locks_left(s) == 0
