"""Stage 9 with real restic 0.20.0 on local repositories (``./dev py-test-restic``): forget by
ids and leftovers, prune frees space, the subset rotation covers every pack, a flipped byte is
found by exactly one subset and at once by "read all data", a removed pack by the structural
part, stale locks, an interrupted prune (M4)."""

import asyncio
import os
import signal
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.db.models import AuditEntry, Operation
from ferryway_central.db.models_destinations import GrantMode, Repository
from ferryway_central.db.models_maintenance import RepositoryCheckState, RetentionPolicyRow
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.destinations import grants
from ferryway_central.maintenance import check, forget, prune
from ferryway_central.maintenance import state as st
from tests.maintenance_fixtures import (
    PASSWORD,
    RESTIC,
    LocalAccess,
    World,
    add_copy,
    make_world,
)

pytestmark = pytest.mark.skipif(not RESTIC, reason="restic not available (./dev py-test-restic)")
T0 = datetime(2026, 11, 1, 2, 30, tzinfo=UTC)


def restic(repo: Path, *args: str, stdin: bytes | None = None, check: bool = True) -> str:
    assert RESTIC is not None
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",  # noqa: S108 - restic needs a HOME; --no-cache keeps it unused
        "RESTIC_PASSWORD": PASSWORD,
        "TZ": "UTC",
    }
    proc = subprocess.run(  # noqa: S603 - test helper, fixed program
        [RESTIC, "-r", str(repo), "--no-cache", *args],
        env=env,
        input=stdin,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"restic {args[0]} exited {proc.returncode}: {proc.stderr[-300:]!r}")
    return proc.stdout.decode()


def backup(repo: Path, at: datetime, content: bytes, tags: list[str], host: str) -> str:
    out = restic(
        repo,
        "backup",
        "--stdin",
        "--stdin-filename",
        "data",
        "--json",
        "--host",
        host,
        "--time",
        at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        *[a for t in tags for a in ("--tag", t)],
        stdin=content,
    )
    for line in reversed(out.splitlines()):
        if '"summary"' in line:
            import json

            return str(json.loads(line)["snapshot_id"])
    raise AssertionError("no snapshot id")


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> World:
    w = await make_world(session_factory, LocalAccess(tmp_path))
    restic(w.runtime.maintenance_access.path(w.repository_id), "init")
    return w


def repo_path(world: World) -> Path:
    path: Path = world.runtime.maintenance_access.path(world.repository_id)
    return path


async def copies_with_snapshots(world: World, days: int, size: int = 2000) -> list[UUID]:
    ids = []
    for day in range(days):
        at = T0 + timedelta(days=day)
        copy_id, op_id = await add_copy(world, at, data_id="0" * 64)
        tags = [f"fw-stack={world.stack_id}", f"fw-op={op_id}"]
        host = str(world.node_id)
        data = backup(repo_path(world), at, os.urandom(size), [*tags, "fw-kind=data"], host)
        meta = backup(repo_path(world), at, os.urandom(64), [*tags, "fw-kind=meta"], host)
        async with world.sessions() as db:
            copy = await db.get(BackupCopy, copy_id)
            assert copy is not None
            copy.data_snapshot_id, copy.meta_snapshot_id = data, meta
            await db.commit()
        ids.append(copy_id)
    return ids


def listed(world: World) -> set[str]:
    import json

    return {s["id"] for s in json.loads(restic(repo_path(world), "snapshots", "--json"))}


async def keep_last(world: World, n: int) -> None:
    async with world.sessions() as db:
        db.add(
            RetentionPolicyRow(
                stack_id=world.stack_id,
                keep_last=n,
                daily=0,
                weekly=0,
                monthly=0,
                yearly=0,
                updated_by="system",
            )
        )
        await db.commit()


async def run(world: World, step: str, **kw: Any) -> st.StepResult:
    ref = await forget.target_ref(world.runtime, world.repository_id)  # type: ignore[arg-type]
    assert ref is not None
    async with world.runtime.maintenance_access.repository(world.repository_id) as cmd:
        if step == "forget":
            return await forget.forget_repository(
                world.runtime,  # type: ignore[arg-type]
                world.repository_id,
                cmd,
                now=kw.pop("now", T0 + timedelta(days=30)),
                **kw,
            )
        if step == "prune":
            return await prune.prune_repository(
                world.runtime,  # type: ignore[arg-type]
                ref,
                cmd,
                now=T0,
                timeout=600,
                **kw,
            )
        return await check.check_target(
            world.runtime,  # type: ignore[arg-type]
            ref,
            cmd,
            now=kw.pop("now", T0),
            timeout=600,
            **kw,
        )


def data_size(world: World) -> int:
    return sum(p.stat().st_size for p in (repo_path(world) / "data").rglob("*") if p.is_file())


async def test_forget_by_ids_leftover_and_prune(world: World) -> None:
    ids = await copies_with_snapshots(world, 4, size=300_000)
    await keep_last(world, 1)
    async with world.sessions() as db:
        rows = {c.id: c for c in await db.scalars(select(BackupCopy))}
        keep = rows[ids[-1]]
        keep_ids = {keep.data_snapshot_id, keep.meta_snapshot_id}
        # A leftover of an interrupted forget: marked, never removed.
        rows[ids[0]].status = "forget_pending"
        await db.commit()
    before = data_size(world)
    result = await run(world, "forget")
    assert result.outcome == "done", result
    assert listed(world) == keep_ids
    async with world.sessions() as db:
        statuses = [(await db.get(BackupCopy, i)).status for i in ids]  # type: ignore[union-attr]
    assert statuses == ["forgotten"] * 3 + ["ok"]
    assert data_size(world) == before  # forget alone frees nothing
    result = await run(world, "prune")
    assert result.outcome == "done", result
    assert data_size(world) < before / 2
    assert (await run(world, "check", read_all=True)).outcome == "passed"


async def test_rotation_covers_every_pack_and_finds_a_flipped_byte(world: World) -> None:
    for day in range(15):
        backup(repo_path(world), T0 + timedelta(days=day), os.urandom(200_000), ["x"], "h")
    packs = restic(repo_path(world), "list", "packs").split()
    groups = 0
    for n in range(1, 9):
        out = restic(repo_path(world), "check", f"--read-data-subset={n}/8")
        line = next(x for x in out.splitlines() if x.startswith("read group"))
        groups += int(line.split(" of ")[1].split()[0])
    assert groups == len(packs)
    # Eight rotating checks read everything once.
    for n in range(8):
        res = await run(world, "check", now=T0 + timedelta(weeks=n))
        assert res.outcome == "passed"
    async with world.sessions() as db:
        state = await db.get(RepositoryCheckState, st.repository_target(world.repository_id))
    assert state is not None and state.last_full_read_at == T0 + timedelta(weeks=7)
    # One byte flipped in the largest pack (a data pack).
    files = sorted(
        (p for p in (repo_path(world) / "data").rglob("*") if p.is_file()),
        key=lambda p: p.stat().st_size,
    )
    victim = files[-1]
    original = victim.read_bytes()
    victim.chmod(0o644)
    flipped = bytearray(original)
    flipped[len(flipped) // 2] ^= 0xFF
    victim.write_bytes(bytes(flipped))
    found = []
    for n in range(8):
        res = await run(world, "check", now=T0 + timedelta(weeks=8 + n))
        found.append(res.outcome)
        if res.outcome == "errors":
            # The rotation stays on the failing subset until it passes: move on by hand.
            async with world.sessions() as db:
                row = await db.get(RepositoryCheckState, st.repository_target(world.repository_id))
                assert row is not None
                row.check_subset_next = row.check_subset_next % 8 + 1
                await db.commit()
    assert found.count("errors") == 1
    res = await run(world, "check", read_all=True)
    assert (res.outcome, res.reason) == ("errors", "check_errors")
    assert res.detail["broken_packs"] == [victim.name]
    async with world.sessions() as db:
        repo = await db.get(Repository, world.repository_id)
        assert repo is not None and repo.status == "check_failed"
        # Backups go on: a write grant is still created on a repository to verify.
        op = Operation(
            type="backup",
            node_id=world.node_id,
            stack_id=world.stack_id,
            status="sent",
            requested_by="system",
            deadline_at=T0 + timedelta(hours=1),
        )
        db.add(op)
        await db.flush()
        grant = await grants.create(db, operation=op, repository=repo, mode=GrantMode.WRITE, now=T0)
        assert grant.id is not None
        await db.rollback()
    assert world.runtime.maintenance_alerts.names()[-1] == "integrity_check_failed"
    victim.write_bytes(original)
    res = await run(world, "check")
    assert res.outcome == "passed"
    async with world.sessions() as db:
        repo = await db.get(Repository, world.repository_id)
    assert repo is not None and repo.status == "ready"
    assert world.runtime.maintenance_alerts.names()[-1] == "integrity_check_passed"


async def test_removed_pack_is_found_by_the_structure(world: World) -> None:
    for day in range(3):
        backup(repo_path(world), T0 + timedelta(days=day), os.urandom(200_000), ["x"], "h")
    files = sorted(
        (p for p in (repo_path(world) / "data").rglob("*") if p.is_file()),
        key=lambda p: p.stat().st_size,
    )
    files[-1].unlink()
    async with world.sessions() as db:
        row = await st.check_state(
            db,
            st.repository_target(world.repository_id),
            destination_id=world.destination_id,
            repository_id=world.repository_id,
        )
        # A subset that does not hold the removed pack, most likely: the structure finds it.
        row.check_subset_next = 1
        await db.commit()
    res = await run(world, "check")
    assert (res.outcome, res.reason) == ("errors", "check_errors")


def _written_locks(world: World) -> list[str]:
    """The lock files restic has finished writing. It writes ``<id>-tmp-<n>`` first and renames
    it to ``<id>``: a command killed before the rename leaves only the temporary file, which
    restic ignores (no lock to refuse, no unlock)."""
    return [p.name for p in (repo_path(world) / "locks").iterdir() if "-tmp-" not in p.name]


async def _stale_lock(world: World) -> None:
    """A restic command killed while it holds its lock (as a central restart would)."""
    assert RESTIC is not None
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "RESTIC_PASSWORD": PASSWORD}  # noqa: S108
    proc = subprocess.Popen(  # noqa: S603 - test helper, fixed program
        [RESTIC, "-r", str(repo_path(world)), "--no-cache", "backup", "--stdin"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(200):
        if _written_locks(world):
            break
        await asyncio.sleep(0.05)
    proc.send_signal(signal.SIGKILL)
    proc.wait()
    assert proc.stdin is not None
    proc.stdin.close()
    assert _written_locks(world)


async def test_stale_lock_is_removed_and_the_command_retried(world: World) -> None:
    await copies_with_snapshots(world, 2)
    await keep_last(world, 1)
    await _stale_lock(world)
    result = await run(world, "forget")
    assert result.outcome == "done", result
    assert len(listed(world)) == 2
    async with world.sessions() as db:
        unlocks = list(
            await db.scalars(select(AuditEntry).where(AuditEntry.action == "maintenance.unlock"))
        )
    # restic 0.20.0 refuses the lock of the killed command (exit 11): the central removed it
    # once and retried.
    assert len(unlocks) == 1 and unlocks[0].outcome == "success"
    assert not any((repo_path(world) / "locks").iterdir())


async def test_interrupted_prune_leaves_a_repository_that_checks(world: World) -> None:
    """M4: SIGKILL during prune, then unlock, a new prune and a check pass."""
    ids = await copies_with_snapshots(world, 6, size=400_000)
    await keep_last(world, 1)
    assert (await run(world, "forget")).outcome == "done"
    assert RESTIC is not None
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "RESTIC_PASSWORD": PASSWORD}  # noqa: S108
    for delay in (0.15, 0.4):
        proc = subprocess.Popen(  # noqa: S603 - test helper, fixed program
            [RESTIC, "-r", str(repo_path(world)), "--no-cache", "prune", "--max-unused", "0"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.sleep(delay)
        proc.send_signal(signal.SIGKILL)
        proc.wait()
    async with world.sessions() as db:
        row = await st.check_state(
            db,
            st.repository_target(world.repository_id),
            destination_id=world.destination_id,
            repository_id=world.repository_id,
        )
        row.unlock_needed = True
        await db.commit()
    assert (await run(world, "forget")).outcome == "done"
    assert (await run(world, "prune")).outcome == "done"
    assert (await run(world, "check", read_all=True)).outcome == "passed"
    async with world.sessions() as db:
        kept = await db.get(BackupCopy, ids[-1])
    assert kept is not None and kept.status == "ok"
