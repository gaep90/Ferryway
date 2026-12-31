"""Second destination of a stack (phase 3) with the real restic 0.20.0 on local repositories
(``./dev py-test-restic``): what is copied and when, the catalog rows, repeats, failures and
retries, cancel, restart, and the locks that let a backup go on. Every value is invented."""

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.backup import locks as op_locks
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation
from ferryway_central.db.models_destinations import Destination, Repository
from ferryway_central.db.models_operations import (
    BackupCopy,
    LockMode,
    LockResource,
    ResourceLock,
)
from ferryway_central.db.models_schedules import Schedule, ScheduleItem, ScheduleScope
from ferryway_central.db.models_seconds import StackSecondDestination
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.maintenance import forget as forgets
from ferryway_central.maintenance import restic as mr
from ferryway_central.moves.service import DestinationChangeService
from ferryway_central.seconds.choice import missing_there
from ferryway_central.seconds.service import SecondCopyService, missing_copies, retry_after
from tests.maintenance_fixtures import Rounds, add_copy
from tests.test_destination_change import (
    Setup,
    backup,
    copies_of,
    make_setup,
    moved,
    needs_restic,
    op_of,
    steps_of,
)

pytestmark = needs_restic


async def with_second(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path, copies: int = 2
) -> tuple[Setup, SecondCopyService]:
    s = await make_setup(session_factory, tmp_path, copies)
    async with session_factory() as db:
        db.add(StackSecondDestination(stack_id=s.stack_id, destination_id=s.new_dest))
        await db.commit()
    return s, SecondCopyService(s.runtime)


async def sweep(svc: SecondCopyService, **kwargs: Any) -> UUID | None:
    op_id = await svc.sweep(**kwargs)
    await svc.wait()
    return op_id


async def link_of(s: Setup) -> StackSecondDestination:
    async with s.sessions() as db:
        link = await db.get(StackSecondDestination, s.stack_id)
        assert link is not None
        return link


async def rows_there(s: Setup) -> list[BackupCopy]:
    target = await s.target()
    if target is None:
        return []
    async with s.sessions() as db:
        query = select(BackupCopy).where(BackupCopy.repository_id == target.id)
        return list(await db.scalars(query))


async def lock_rows(s: Setup) -> int:
    async with s.sessions() as db:
        return len(list(await db.scalars(select(ResourceLock))))


async def test_copies_what_is_missing_once(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path)
    async with session_factory() as db:
        first = await db.get(BackupCopy, s.copies[0])
        assert first is not None
        first.pinned = True
        await db.commit()
    op_id = await sweep(svc)
    assert op_id is not None
    op = await op_of(s, op_id)
    assert (op.status, op.failure_reason, op.node_id) == ("succeeded", None, None)
    assert set((await steps_of(s, op_id)).values()) == {"done"}

    rows = {r.origin_copy_id: r for r in await rows_there(s)}
    assert set(rows) == set(s.copies)
    target = await s.target()
    assert target is not None and target.status == "ready"
    there = {snap["id"] for snap in s.access.snapshots(target.id)}
    assert there == {i for r in rows.values() for i in (r.data_snapshot_id, r.meta_snapshot_id)}
    assert rows[s.copies[0]].pinned and not rows[s.copies[1]].pinned
    assert all(r.operation_id is None for r in rows.values())
    # Same chunk boundaries: the second can become the main one without a full upload.
    mine, theirs = s.access.config(s.source), s.access.config(target.id)
    assert mine["chunker_polynomial"] == theirs["chunker_polynomial"]
    assert (await link_of(s)).last_success_at is not None
    assert await lock_rows(s) == 0 and not LOCKS.in_maintenance(target.id)

    assert await sweep(svc) is None  # nothing is missing
    async with session_factory() as db:  # retention there removed one: it is not copied again
        gone = await db.get(BackupCopy, rows[s.copies[0]].id)
        assert gone is not None
        gone.status = "forgotten"
        await db.commit()
    assert await sweep(svc) is None


async def test_hot_image_and_unfinished_copies_stay_out(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path, copies=4)
    async with session_factory() as db:
        for copy_id, change in zip(
            s.copies,
            ({"hot": True, "kind": "migration"}, {"kind": "image"}, {"status": "meta_pending"}, {}),
            strict=True,
        ):
            copy = await db.get(BackupCopy, copy_id)
            for name, value in change.items():
                setattr(copy, name, value)
        await db.commit()
        assert [c.id for c in await missing_copies(db, s.source, None)] == [s.copies[3]]
    await sweep(svc)
    assert [r.origin_copy_id for r in await rows_there(s)] == [s.copies[3]]


async def test_waits_for_rounds_and_maintenance(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path, copies=1)
    rounds = s.runtime.rounds_gate = Rounds()
    rounds.running = True
    assert await sweep(svc) is None
    rounds.running = False
    async with session_factory() as db:
        other = Operation(
            type="check", status="running", requested_by="system", deadline_at=utcnow()
        )
        db.add(other)
        await db.flush()
        wanted = [(LockResource.REPOSITORY, s.source, LockMode.EXCLUSIVE)]
        assert await op_locks.try_acquire(db, other.id, wanted)
        await db.commit()
        other_id = other.id
    assert await sweep(svc) is None
    link = await link_of(s)
    assert link.failures == 0 and link.next_try_at is not None  # not a failure: soon again
    async with session_factory() as db:
        await op_locks.release(db, other_id)
        await db.commit()
    assert await sweep(svc, now=utcnow() + timedelta(minutes=10)) is not None
    assert len(await rows_there(s)) == 1


async def test_a_backup_goes_on_meanwhile(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, svc = await with_second(session_factory, tmp_path, copies=1)
    real, inside, go = mr.run, asyncio.Event(), asyncio.Event()

    async def slow(cmd: mr.Command, *args: str, **kwargs: Any) -> mr.Result:
        if args[0] == "copy":
            inside.set()
            await go.wait()
        return await real(cmd, *args, **kwargs)

    monkeypatch.setattr(mr, "run", slow)
    op_id = await svc.sweep()
    await asyncio.wait_for(inside.wait(), 30)
    async with session_factory() as db:
        other = Operation(
            type="backup", status="pending", requested_by="system", deadline_at=utcnow()
        )
        db.add(other)
        await db.flush()
        shared = [(LockResource.REPOSITORY, s.source, LockMode.SHARED)]
        assert await op_locks.try_acquire(db, other.id, shared)
        await db.rollback()
    backup(s.access, s.source, utcnow(), b"new data", ["fw-kind=data"], s.node_id)
    go.set()
    await svc.wait()
    assert op_id is not None and (await op_of(s, op_id)).status == "succeeded"


async def test_failures_wait_longer_and_a_success_clears_them(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path, copies=1)
    s.access.path(s.source).rename(tmp_path / "away")
    op_id = await sweep(svc)
    assert op_id is not None and (await op_of(s, op_id)).status == "failed"
    link = await link_of(s)
    assert link.failures == 1 and link.last_reason
    assert await lock_rows(s) == 0
    assert await sweep(svc) is None  # not before its time
    assert [retry_after(n) for n in (1, 2, 3, 9)] == [
        timedelta(minutes=15),
        timedelta(hours=1),
        timedelta(hours=6),
        timedelta(hours=6),
    ]
    (tmp_path / "away").rename(s.access.path(s.source))
    op_id = await sweep(svc, now=utcnow() + timedelta(minutes=16))
    assert op_id is not None and (await op_of(s, op_id)).status == "succeeded"
    link = await link_of(s)
    assert (link.failures, link.last_reason, link.next_try_at) == (0, None, None)


@pytest.mark.parametrize("how", ["cancel", "restart"])
async def test_cut_halfway_leaves_no_lock_and_is_repeated(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    s, svc = await with_second(session_factory, tmp_path)
    real, copied = mr.run, asyncio.Event()

    async def cut(cmd: mr.Command, *args: str, **kwargs: Any) -> mr.Result:
        result = await real(cmd, *args, **kwargs)
        if args[0] == "copy":  # the snapshots are there, their rows are not
            copied.set()
            await asyncio.sleep(3600)
        return result

    monkeypatch.setattr(mr, "run", cut)
    op_id = await svc.sweep()
    assert op_id is not None
    await asyncio.wait_for(copied.wait(), 30)
    if how == "cancel":
        assert await svc.cancel(op_id)
        await svc.wait()
        assert (await op_of(s, op_id)).status == "cancelled"
    else:
        await svc.close()
        assert await rows_there(s) == []
        svc = SecondCopyService(s.runtime)
        assert await svc.recover() == 1
        op = await op_of(s, op_id)
        assert (op.status, op.failure_reason) == ("failed", "interrupted")
    assert await lock_rows(s) == 0
    monkeypatch.setattr(mr, "run", real)
    again = await sweep(svc, now=utcnow() + timedelta(hours=7))
    assert again is not None and (await op_of(s, again)).status == "succeeded"
    target = await s.target()
    assert target is not None
    assert len(s.access.snapshots(target.id)) == 4  # two copies, no double
    assert len(await rows_there(s)) == 2


async def test_no_copy_to_a_disabled_destination(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path, copies=1)
    async with session_factory() as db:
        dest = await db.get(Destination, s.new_dest)
        assert dest is not None
        dest.enabled = False
        await db.commit()
    assert await sweep(svc) is None


async def unlink(s: Setup) -> None:
    async with s.sessions() as db:
        await db.delete(await db.get(StackSecondDestination, s.stack_id))
        await db.commit()


async def test_an_emptied_destination_chosen_again_is_filled_again(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path)
    assert await sweep(svc) is not None
    target = await s.target()
    assert target is not None
    await unlink(s)
    async with s.access.repository(target.id) as cmd:  # "delete the old copies"
        result = await forgets.forget_repository(
            s.runtime,  # type: ignore[arg-type]
            target.id,
            cmd,
            now=utcnow(),
            everything=True,
        )
    assert result.outcome == "done" and s.access.snapshots(target.id) == []
    async with session_factory() as db:
        db.add(StackSecondDestination(stack_id=s.stack_id, destination_id=s.new_dest))
        await db.commit()
        assert len(await missing_copies(db, s.source, target.id)) == 2
    op_id = await sweep(svc)
    assert op_id is not None and (await op_of(s, op_id)).status == "succeeded"
    live = [r for r in await rows_there(s) if r.status == "ok"]
    assert {r.origin_copy_id for r in live} == set(s.copies)
    assert len(s.access.snapshots(target.id)) == 4
    assert await sweep(svc) is None


async def test_the_main_destination_moves_to_a_former_second_one(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path)
    assert await sweep(svc) is not None
    async with session_factory() as db:  # retention left this one only there
        gone = await db.get(BackupCopy, s.copies[0])
        assert gone is not None
        gone.status = "forgotten"
        await db.commit()
    (alone,) = [r.id for r in await rows_there(s) if r.origin_copy_id == s.copies[0]]
    await unlink(s)
    op = await moved(s, DestinationChangeService(s.runtime))  # type: ignore[arg-type]
    assert op.status == "succeeded", (op.failure_reason, op.result)
    target = await s.target()
    assert target is not None
    live = {c.id: c for c in await copies_of(s) if c.status == "ok"}
    assert set(live) == {alone, s.copies[1]}
    assert all(c.repository_id == target.id and c.origin_copy_id is None for c in live.values())
    there = {snap["id"] for snap in s.access.snapshots(target.id)}
    assert there == {i for c in live.values() for i in (c.data_snapshot_id, c.meta_snapshot_id)}


async def test_a_cancel_that_comes_at_the_end_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s, svc = await with_second(session_factory, tmp_path)
    ending, go = asyncio.Event(), asyncio.Event()
    real = svc._close

    async def slow(*args: Any) -> None:
        ending.set()
        await go.wait()
        await real(*args)

    monkeypatch.setattr(svc, "_close", slow)
    op_id = await svc.sweep()
    assert op_id is not None
    await asyncio.wait_for(ending.wait(), 60)
    assert not await svc.cancel(op_id)
    go.set()
    await svc.wait()
    assert (await op_of(s, op_id)).status == "succeeded"
    assert await lock_rows(s) == 0


async def test_copies_a_schedule_sends_elsewhere_reach_the_second_destination(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    s, svc = await with_second(session_factory, tmp_path)
    assert await sweep(svc) is not None
    async with session_factory() as db:
        third = Destination(name="nas-third", kind="local", params={"path": "/srv/example-third"})
        db.add(third)
        await db.flush()
        repo = Repository(stack_id=s.stack_id, destination_id=third.id, status="ready")
        repo.path = f"repos/{repo.id}"
        schedule = Schedule(
            name="elsewhere",
            at_time="02:30",
            weekdays=[0],
            time_zone="UTC",
            active_since=utcnow(),
            created_by="x",
        )
        db.add_all([repo, schedule])
        await db.flush()
        db.add(ScheduleItem(schedule_id=schedule.id, stack_id=s.stack_id, position=0))
        db.add(ScheduleScope(schedule_id=schedule.id, destination_id=third.id))
        await db.commit()
        third_repo = repo.id
    s.access.run(third_repo, "init")
    at = utcnow() - timedelta(hours=30)
    copy_id, op_id = await add_copy(s.world, at, data_id="e" * 64)
    tags = [f"fw-stack={s.stack_id}", f"fw-op={op_id}"]
    data = backup(s.access, third_repo, at, b"data", [*tags, "fw-kind=data"], s.node_id)
    meta = backup(s.access, third_repo, at, b"meta", [*tags, "fw-kind=meta"], s.node_id)
    async with session_factory() as db:
        repo = await db.get(Repository, third_repo)
        copy = await db.get(BackupCopy, copy_id)
        assert repo is not None and copy is not None
        repo.restic_id = s.access.config(third_repo)["id"]
        copy.repository_id = third_repo
        copy.data_snapshot_id, copy.meta_snapshot_id = data, meta
        await db.commit()
        assert [c.id for c in await missing_there(db, s.stack_id)] == [copy_id]
    op = await sweep(svc)
    assert op is not None, "nothing is missing for it"
    assert (await op_of(s, op)).status == "succeeded"
    assert {r.origin_copy_id for r in await rows_there(s)} == {*s.copies, copy_id}
    assert await sweep(svc) is None
