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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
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
    assert s.access.snapshots(s.source) == []
    assert await locks_left(s) == 0
    assert not LOCKS.in_maintenance(s.source) and not LOCKS.in_maintenance(target.id)
    async with s.sessions() as db:
        actions = [a.action for a in await db.scalars(select(AuditEntry))]
    assert "stack.destination.moved" in actions and "stack.destination.change" in actions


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


class Gate:
    """Stops the operation after a chosen restic command (wraps ``run_with_unlock``)."""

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
async def test_cancel_during_the_copy_undoes_the_new_side(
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
    # Maintenance runs on the new repository (in-memory mark).
    target = await s.target()
    assert target is not None
    LOCKS.mark(target.id)
    try:
        assert await code() == "repository_busy"
    finally:
        LOCKS.release(target.id)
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
