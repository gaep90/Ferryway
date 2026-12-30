"""Stage 9 forget step with a fake restic program: catalog-to-plan mapping, retention times and
the clock guard, the five reconcile cases, the restartable forget, the M1 behaviour (a missing
id makes restic remove nothing), secrets never stored."""

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.backup.service import BackupService
from ferryway_central.db.models import AuditEntry, Operation
from ferryway_central.db.models_destinations import Destination, Repository, StackDestination
from ferryway_central.db.models_maintenance import UnknownSnapshot
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy, OperationLog
from ferryway_central.db.models_seconds import StackSecondDestination
from ferryway_central.maintenance import forget, plan
from ferryway_central.maintenance import settings as ms
from ferryway_central.retention import CopyKind, CopyRecord, RetentionPolicy, plan_retention
from tests.maintenance_fixtures import (
    PASSWORD,
    FakeAccess,
    InUse,
    World,
    add_copy,
    hexid,
    make_world,
    snap,
)

T0 = datetime(2026, 11, 1, 2, 30, tzinfo=UTC)


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> World:
    return await make_world(session_factory, FakeAccess(tmp_path))


def access(world: World) -> FakeAccess:
    assert isinstance(world.runtime.maintenance_access, FakeAccess)
    return world.runtime.maintenance_access


async def daily_copies(world: World, days: int, *, with_meta: bool = True) -> list[UUID]:
    """One copy a day from T0 with real-looking snapshots in the fake repository."""
    fake = access(world)
    state = fake.state(world.repository_id)
    ids = []
    for day in range(days):
        at = T0 + timedelta(days=day)
        data, meta = hexid(day + 1, "d"), hexid(day + 1, "e") if with_meta else None
        copy_id, op_id = await add_copy(world, at, data_id=data, meta_id=meta)
        ids.append(copy_id)
        tags = [f"fw-stack={world.stack_id}", f"fw-op={op_id}"]
        state["snapshots"].append(
            snap(data, at, host=str(world.node_id), tags=[*tags, "fw-kind=data"])
        )
        if meta:
            state["snapshots"].append(
                snap(meta, at, host=str(world.node_id), tags=[*tags, "fw-kind=meta"])
            )
    fake.write(world.repository_id, state)
    return ids


async def run_forget(world: World, now: datetime, **kw: Any) -> forget.st.StepResult:
    async with access(world).repository(world.repository_id) as cmd:
        return await forget.forget_repository(
            world.runtime,  # type: ignore[arg-type]
            world.repository_id,
            cmd,
            now=now,
            **kw,
        )


async def copies(world: World) -> dict[UUID, BackupCopy]:
    async with world.sessions() as db:
        return {c.id: c for c in await db.scalars(select(BackupCopy))}


# --- mapping and times ------------------------------------------------------------------


def _copy(**kw: Any) -> BackupCopy:
    base: dict[str, Any] = {
        "id": uuid4(),
        "stack_id": uuid4(),
        "repository_id": uuid4(),
        "kind": "scheduled",
        "data_snapshot_id": "1" * 64,
        "complete": True,
        "status": "ok",
        "pinned": False,
        "created_at": T0,
        "retention_time": T0,
    }
    base.update(kw)
    return BackupCopy(**base)


def test_records_from_catalog_rows() -> None:
    assert plan.record_of(_copy(kind="image"), False) is None
    record = plan.record_of(_copy(kind="pre_restore"), True)
    assert record is not None and record.kind is CopyKind.PRE_RESTORE and record.pinned
    views = plan.build_plan(
        [
            _copy(retention_time=T0, status="meta_pending"),
            _copy(retention_time=T0 + timedelta(days=1)),
        ],
        ms.PolicyCounts(keep_last=1, daily=0, weekly=0, monthly=0, yearly=0),
        now=T0 + timedelta(days=2),
        tz=ZoneInfo("UTC"),
        in_use=set(),
    )
    assert views.forget == [] and [r for _c, r in views.deferred] == ["meta_pending"]


def test_in_use_copy_is_kept_with_its_own_reason() -> None:
    old, new = _copy(retention_time=T0), _copy(retention_time=T0 + timedelta(days=1))
    view = plan.build_plan(
        [old, new],
        ms.PolicyCounts(keep_last=1, daily=0, weekly=0, monthly=0, yearly=0),
        now=T0 + timedelta(days=2),
        tz=ZoneInfo("UTC"),
        in_use={old.id},
    )
    assert view.forget == []
    assert view.reasons[old.id] == [{"rule": "in_use", "period": None}]
    assert view.state_of(old.id) == "in_use"
    assert plan.protected_reason(view, old) == "copy_in_use"
    assert plan.protected_reason(view, new) == "copy_protected"


def test_the_last_copy_with_data_is_kept_and_protected() -> None:
    # Owner decision of 11 Dec: definition-only copies never push out the copy with data.
    data = _copy(retention_time=T0)
    empty = [_copy(retention_time=T0 + timedelta(days=d), definition_only=True) for d in (1, 2, 3)]
    view = plan.build_plan(
        [data, *empty],
        ms.PolicyCounts(keep_last=1, daily=0, weekly=0, monthly=0, yearly=0),
        now=T0 + timedelta(days=4),
        tz=ZoneInfo("UTC"),
        in_use=set(),
    )
    assert plan.record_of(empty[0], False).definition_only  # type: ignore[union-attr]
    assert view.reasons[data.id] == [{"rule": "last_with_data", "period": None}]
    assert sorted(view.forget) == sorted([empty[0].id, empty[1].id])
    assert plan.protected_reason(view, data) == "copy_protected"


def test_retention_time_is_clamped_to_the_operation_window() -> None:
    op = Operation(
        sent_at=T0, started_at=T0 + timedelta(seconds=5), finished_at=T0 + timedelta(minutes=9)
    )
    inside = _copy(snapshot_time=T0 + timedelta(minutes=3), created_at=T0)
    assert plan.retention_time(inside, op) == (T0 + timedelta(minutes=3), False)
    forged = _copy(snapshot_time=T0 + timedelta(days=30), created_at=T0)
    assert plan.retention_time(forged, op) == (T0 + timedelta(seconds=5), True)
    early = _copy(snapshot_time=T0 - timedelta(hours=2), created_at=T0)
    assert plan.retention_time(early, op)[1] is True
    assert plan.retention_time(forged, None) == (T0 + timedelta(days=30), False)


async def test_forged_time_gets_a_warning(world: World) -> None:
    await daily_copies(world, 1)
    copy_id, _ = await add_copy(
        world,
        T0 + timedelta(days=1),
        data_id=hexid(99, "d"),
        snapshot_time=T0 + timedelta(days=300),
    )
    fake = access(world)
    state = fake.state(world.repository_id)
    state["snapshots"].append(snap(hexid(99, "d"), T0, host=str(world.node_id)))
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=2))
    assert result.outcome == "done"
    row = (await copies(world))[copy_id]
    assert row.warnings == [plan.TIME_MISMATCH]
    assert row.retention_time is not None and row.retention_time < T0 + timedelta(days=2)


async def test_clock_guard_refuses_and_writes_nothing(world: World) -> None:
    await daily_copies(world, 3)
    result = await run_forget(world, T0)  # earlier than the newest copy
    assert (result.outcome, result.reason) == ("not_run", "clock_behind")
    rows = await copies(world)
    assert all(c.retention_time is None and c.status == "ok" for c in rows.values())
    assert "forget" not in [c[0] for c in access(world).state(world.repository_id)["calls"]]


# --- forget ------------------------------------------------------------------------------


async def test_policy_forgets_by_ids_and_keeps_the_rest(world: World) -> None:
    ids = await daily_copies(world, 10)
    async with world.sessions() as db:
        from ferryway_central.db.models_maintenance import RetentionPolicyRow

        db.add(
            RetentionPolicyRow(
                stack_id=world.stack_id,
                keep_last=3,
                daily=0,
                weekly=0,
                monthly=0,
                yearly=0,
                updated_by="system",
            )
        )
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=11))
    assert result.outcome == "done", result
    rows = await copies(world)
    live = [i for i in ids if rows[i].status == "ok"]
    assert live == ids[-3:]
    assert all(rows[i].status == "forgotten" and rows[i].forgotten_at for i in ids[:-3])
    assert rows[ids[-1]].retention_reasons is not None
    calls = access(world).state(world.repository_id)["calls"]
    forgets = [c for c in calls if c[0] == "forget"]
    assert len(forgets) == 1 and len(forgets[0]) == 1 + 14  # 7 copies, data and meta each
    assert all("--prune" not in c and not any(a.startswith("--keep") for a in c) for c in calls)
    async with world.sessions() as db:
        entry = await db.scalar(select(AuditEntry).where(AuditEntry.action == "maintenance.forget"))
    assert entry is not None and entry.detail["forgotten"] == 7


async def test_crash_after_forget_pending_is_completed(world: World) -> None:
    ids = await daily_copies(world, 3)
    async with world.sessions() as db:
        row = await db.get(BackupCopy, ids[0])
        assert row is not None
        row.status = "forget_pending"
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=4))
    assert result.outcome == "done"
    rows = await copies(world)
    assert rows[ids[0]].status == "forgotten"
    remaining = {s["id"] for s in access(world).state(world.repository_id)["snapshots"]}
    assert hexid(1, "d") not in remaining and hexid(1, "e") not in remaining


async def test_failed_call_keeps_the_rest_forget_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await daily_copies(world, 4, with_meta=False)
    async with world.sessions() as db:
        from ferryway_central.db.models_maintenance import RetentionPolicyRow

        db.add(
            RetentionPolicyRow(
                stack_id=world.stack_id,
                keep_last=1,
                daily=0,
                weekly=0,
                monthly=0,
                yearly=0,
                updated_by="system",
            )
        )
        await db.commit()
    monkeypatch.setattr(forget, "FORGET_BATCH", 1)
    fake = access(world)
    state = fake.state(world.repository_id)
    state["exit"] = {"forget": [0, 1, 1]}
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=5))
    assert (result.outcome, result.reason) == ("failed", "forget_failed")
    statuses = [(await copies(world))[i].status for i in ids]
    assert statuses == ["forgotten", "forget_pending", "forget_pending", "ok"]
    # The next run finishes the job.
    result = await run_forget(world, T0 + timedelta(days=5))
    assert result.outcome == "done"
    assert [(await copies(world))[i].status for i in ids] == ["forgotten"] * 3 + ["ok"]


async def test_only_listed_ids_are_given_to_forget(world: World) -> None:
    """M1: restic removes nothing when one id is missing, so a copy whose metadata snapshot
    is gone is forgotten by its data id alone (and the metadata is flagged first)."""
    ids = await daily_copies(world, 3)
    fake = access(world)
    state = fake.state(world.repository_id)
    state["snapshots"] = [s for s in state["snapshots"] if s["id"] != hexid(1, "e")]
    fake.write(world.repository_id, state)
    async with world.sessions() as db:
        from ferryway_central.db.models_maintenance import RetentionPolicyRow

        db.add(
            RetentionPolicyRow(
                stack_id=world.stack_id,
                keep_last=1,
                daily=0,
                weekly=0,
                monthly=0,
                yearly=0,
                updated_by="system",
            )
        )
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=4))
    assert result.outcome == "done"
    rows = await copies(world)
    # The copy whose metadata vanished went back to meta_pending: deferred, not forgotten.
    assert rows[ids[0]].status == "meta_pending" and rows[ids[0]].warnings == ["meta_missing"]
    assert rows[ids[1]].status == "forgotten"
    forgets = [c for c in fake.state(world.repository_id)["calls"] if c[0] == "forget"]
    assert all(hexid(1, "e") not in c for c in forgets)


# --- reconcile ---------------------------------------------------------------------------


async def test_reconcile_cases(world: World) -> None:
    ids = await daily_copies(world, 2)
    host = str(world.node_id)
    fake = access(world)
    state = fake.state(world.repository_id)
    # 2. leftover of a forgotten copy
    async with world.sessions() as db:
        row = await db.get(BackupCopy, ids[0])
        assert row is not None
        row.status = "forgotten"
        # 3. a finished backup with no copy row: adopted
        orphan_op = Operation(
            type="backup",
            node_id=world.node_id,
            stack_id=world.stack_id,
            status="succeeded",
            requested_by="system",
            deadline_at=T0,
            created_at=T0 + timedelta(days=1, minutes=30),
            sent_at=T0 + timedelta(days=1, minutes=30),
            finished_at=T0 + timedelta(days=1, minutes=40),
            repository_id=world.repository_id,
            copy_kind="scheduled",
        )
        db.add(orphan_op)
        await db.commit()
    tags = [f"fw-stack={world.stack_id}", f"fw-op={orphan_op.id}"]
    at = T0 + timedelta(days=1, minutes=35)
    state["snapshots"].append(snap(hexid(50, "d"), at, host=host, tags=[*tags, "fw-kind=data"]))
    # 4. the central's metadata write of a meta_pending copy
    pending_id, pending_op = await add_copy(
        world, T0 + timedelta(days=1, hours=1), data_id=hexid(60, "d"), status="meta_pending"
    )
    ptags = [f"fw-stack={world.stack_id}", f"fw-op={pending_op}"]
    at = T0 + timedelta(days=1, hours=1)
    state["snapshots"].append(snap(hexid(60, "d"), at, host=host, tags=[*ptags, "fw-kind=data"]))
    state["snapshots"].append(snap(hexid(60, "e"), at, host=host, tags=[*ptags, "fw-kind=meta"]))
    # 3b. the first pass of that finished backup: removed, never counted nor reported
    state["snapshots"].append(snap(hexid(51, "d"), at, host=host, tags=[*tags, "fw-kind=hot"]))
    # 5. unknown: forged tags, control characters in the host name, very long values
    state["snapshots"].append(
        snap(
            hexid(70, "a"),
            T0,
            host="evil\x1b[31mhost‮" + "x" * 200,
            tags=[f"fw-op={uuid4()}", "fw-kind=data", *[f"t{i}" for i in range(40)]],
            paths=["/x\n/y"],
        )
    )
    fake.write(world.repository_id, state)
    world.runtime.backups = BackupService(world.runtime)  # type: ignore[arg-type]
    result = await run_forget(world, T0 + timedelta(days=3))
    await world.runtime.backups.close()
    assert result.outcome == "done", result
    assert result.detail["unknown"] == 1
    remaining = {s["id"] for s in fake.state(world.repository_id)["snapshots"]}
    assert hexid(1, "d") not in remaining  # leftover forgotten again
    assert hexid(51, "d") not in remaining and hexid(50, "d") in remaining
    assert hexid(70, "a") in remaining  # never deleted by itself
    async with world.sessions() as db:
        adopted = await db.scalar(
            select(BackupCopy).where(BackupCopy.data_snapshot_id == hexid(50, "d"))
        )
        unknown = list(await db.scalars(select(UnknownSnapshot)))
        pending = await db.get(BackupCopy, pending_id)
    assert adopted is not None and adopted.operation_id == orphan_op.id
    assert pending is not None and pending.status == "meta_pending"
    assert len(unknown) == 1
    row = unknown[0]
    assert row.hostname is not None and "\x1b" not in row.hostname and "‮" not in row.hostname
    assert len(row.hostname) == 64 and row.tags is not None and len(row.tags) == 20
    assert row.paths == ["/x/y"]
    alerts = world.runtime.maintenance_alerts.names()
    assert alerts == ["unknown_copy"]
    # Seen again: no second alert. Gone: closed.
    await run_forget(world, T0 + timedelta(days=3))
    assert world.runtime.maintenance_alerts.names() == ["unknown_copy"]
    state = fake.state(world.repository_id)
    state["snapshots"] = [s for s in state["snapshots"] if s["id"] != hexid(70, "a")]
    fake.write(world.repository_id, state)
    await run_forget(world, T0 + timedelta(days=3))
    assert world.runtime.maintenance_alerts.names() == ["unknown_copy", "unknown_copy_closed"]


async def test_missing_copy_marks_the_repository_to_verify(world: World) -> None:
    ids = await daily_copies(world, 2)
    fake = access(world)
    state = fake.state(world.repository_id)
    state["snapshots"] = [s for s in state["snapshots"] if s["id"] != hexid(1, "d")]
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=3))
    assert result.detail["missing"] == 1
    assert (await copies(world))[ids[0]].status == "missing"
    async with world.sessions() as db:
        repo = await db.get(Repository, world.repository_id)
    assert repo is not None and repo.status == "check_failed"
    assert world.runtime.maintenance_alerts.events[0] == (
        "integrity_check_failed",
        {"target": f"repository:{world.repository_id}", "reason": "copy_missing", "n": 1},
    )


async def test_missing_copy_listed_again_is_live_again(world: World) -> None:
    """One wrong or empty listing must not lose copies for good: a missing copy whose data
    snapshot is listed again comes back (never through the orphan adoption)."""
    ids = await daily_copies(world, 3)
    fake = access(world)
    full = fake.state(world.repository_id)
    gone = {hexid(1, "d"), hexid(1, "e"), hexid(2, "d")}
    fake.write(
        world.repository_id,
        {**full, "snapshots": [s for s in full["snapshots"] if s["id"] not in gone]},
    )
    result = await run_forget(world, T0 + timedelta(days=4))
    assert result.detail["missing"] == 2
    rows = await copies(world)
    assert rows[ids[0]].status == "missing" and rows[ids[1]].status == "missing"
    # The listing is complete again, except the metadata snapshot of the second copy.
    state = fake.state(world.repository_id)
    state["snapshots"] = [s for s in full["snapshots"] if s["id"] != hexid(2, "e")]
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=4))
    assert result.detail["found_again"] == 2 and result.detail["missing"] == 0
    assert result.detail["unknown"] == 0
    rows = await copies(world)
    assert rows[ids[0]].status == "ok" and rows[ids[0]].meta_snapshot_id == hexid(1, "e")
    assert rows[ids[1]].status == "meta_pending" and rows[ids[1]].meta_snapshot_id is None
    assert rows[ids[1]].warnings == ["meta_missing"]
    async with world.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(UnknownSnapshot)) == 0


async def test_delete_by_hand_refuses_protected_copies(world: World) -> None:
    ids = await daily_copies(world, 3)
    in_use = InUse()
    world.runtime.copies_in_use = in_use
    in_use.copies.add(ids[0])
    result = await run_forget(world, T0 + timedelta(days=4), only={ids[0]})
    assert (result.outcome, result.reason) == ("refused", "copy_in_use")
    result = await run_forget(world, T0 + timedelta(days=4), only={ids[2]})
    assert (result.outcome, result.reason) == ("refused", "copy_protected")
    result = await run_forget(world, T0 + timedelta(days=4), only={ids[1]})
    assert result.outcome == "done"
    assert (await copies(world))[ids[1]].status == "forgotten"


async def _link(world: World, *, here: bool) -> None:
    """Link the stack to this repository's destination, or to another one (the repository is
    then a copy left on an old destination)."""
    async with world.sessions() as db:
        destination_id = world.destination_id
        if not here:
            other = Destination(name="local-newer", kind="local", params={"path": "/srv/newer"})
            db.add(other)
            await db.flush()
            destination_id = other.id
        db.add(StackDestination(stack_id=world.stack_id, destination_id=destination_id))
        await db.commit()


async def test_old_destination_copies_all_go_the_protected_ones_too(world: World) -> None:
    """Owner decision of 15 Dec: every copy left on an old destination is deleted, the newest
    (protected by retention) too; a pinned copy stays, a missing one is cleared."""
    ids = await daily_copies(world, 4)
    await _link(world, here=False)
    async with world.sessions() as db:
        pinned = await db.get(BackupCopy, ids[1])
        assert pinned is not None
        pinned.pinned = True
        await db.commit()
    fake = access(world)
    state = fake.state(world.repository_id)
    gone = (hexid(1, "d"), hexid(1, "e"))
    state["snapshots"] = [s for s in state["snapshots"] if s["id"] not in gone]
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=5), everything=True)
    assert result.outcome == "done", result
    assert result.detail["refused"] == {str(ids[1]): "copy_pinned"}
    assert result.detail["missing_cleared"] == 1 and result.detail["forgotten"] == 2
    rows = await copies(world)
    assert [rows[i].status for i in ids] == ["forgotten", "ok", "forgotten", "forgotten"]
    remaining = {s["id"] for s in fake.state(world.repository_id)["snapshots"]}
    assert remaining == {hexid(2, "d"), hexid(2, "e")}


async def test_old_destination_copies_stay_once_it_is_current_again(world: World) -> None:
    """A change back to this destination after the request: nothing is marked or forgotten."""
    ids = await daily_copies(world, 2)
    await _link(world, here=True)
    result = await run_forget(world, T0 + timedelta(days=3), everything=True)
    assert (result.outcome, result.reason) == ("refused", "current_destination")
    rows = await copies(world)
    assert [rows[i].status for i in ids] == ["ok", "ok"]
    assert len(access(world).state(world.repository_id)["snapshots"]) == 4


async def test_old_copies_stay_once_it_is_the_second_destination(world: World) -> None:
    """Chosen as the second destination after the request: nothing is marked or forgotten."""
    ids = await daily_copies(world, 2)
    await _link(world, here=False)
    async with world.sessions() as db:
        db.add(StackSecondDestination(stack_id=world.stack_id, destination_id=world.destination_id))
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=3), everything=True)
    assert (result.outcome, result.reason) == ("refused", "current_destination")
    rows = await copies(world)
    assert [rows[i].status for i in ids] == ["ok", "ok"]


@pytest.mark.parametrize("which", ["final", "return"])
@pytest.mark.parametrize("promoted", [False, True])
async def test_a_migrations_copy_is_kept_on_both_destinations(
    world: World, which: str, promoted: bool
) -> None:
    """The final copy of a confirmed migration, and the one made before the way back, follow
    the normal rules in either repository of the stack, also after a promotion."""
    ids = await daily_copies(world, 3)
    here, there = ids[2], uuid4()
    async with world.sessions() as db:
        other = Destination(name="local-2", kind="local", params={"path": "/srv/second"})
        db.add(other)
        await db.flush()
        repo = Repository(stack_id=world.stack_id, destination_id=other.id, status="ready")
        repo.path = f"repos/{repo.id}"
        db.add(repo)
        await db.flush()
        mig = StackMigration(
            state="closed" if which == "final" else "returned",
            stack_id=world.stack_id,
            origin_node_id=world.node_id,
            target_node_id=world.node_id,
            created_by="test",
            confirmed_at=T0 if which == "final" else None,
        )
        if which == "final":
            mig.final_copy_id = there
        else:
            mig.result = {"return_copy_id": str(there)}
        db.add(mig)
        await db.flush()
        row = await db.get(BackupCopy, here)
        assert row is not None
        row.kind, row.migration_id = "migration", mig.id
        row.origin_copy_id = None if promoted else there
        db.add(
            BackupCopy(
                id=there,
                stack_id=world.stack_id,
                repository_id=repo.id,
                kind="migration",
                migration_id=mig.id,
                origin_copy_id=here if promoted else None,
                data_snapshot_id="e" * 64,
                snapshot_time=row.snapshot_time,
                status="ok",
            )
        )
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=4))
    assert result.outcome == "done", result
    assert (await copies(world))[here].status == "ok"


async def test_old_destination_deletion_stopped_halfway_is_finished_by_a_new_run(
    world: World,
) -> None:
    """The second listing fails after the forget: the run fails (never "done" with nothing
    deleted) and its copies stay chosen for removal; a new run clears them."""
    ids = await daily_copies(world, 2)
    await _link(world, here=False)
    fake = access(world)
    state = fake.state(world.repository_id)
    state["exit"] = {"snapshots": [0, 1]}
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=3), everything=True)
    assert (result.outcome, result.reason) == ("failed", "unreachable"), result
    rows = await copies(world)
    assert [rows[i].status for i in ids] == ["forget_pending", "forget_pending"]
    assert fake.state(world.repository_id)["snapshots"] == []
    result = await run_forget(world, T0 + timedelta(days=3), everything=True)
    assert (result.outcome, result.reason) == ("done", None), result
    assert result.detail["leftovers_cleared"] == 2 and "refused" not in result.detail
    rows = await copies(world)
    assert [rows[i].status for i in ids] == ["forgotten", "forgotten"]


async def test_old_destination_refusals_with_missing_copies_cleared_are_done(
    world: World,
) -> None:
    """Every live copy refused but a missing one cleared: done, the refusal kept as a warning
    (the cleared copy is never left without a word)."""
    ids = await daily_copies(world, 2)
    await _link(world, here=False)
    async with world.sessions() as db:
        pinned = await db.get(BackupCopy, ids[1])
        assert pinned is not None
        pinned.pinned = True
        await db.commit()
    fake = access(world)
    state = fake.state(world.repository_id)
    gone = (hexid(1, "d"), hexid(1, "e"))
    state["snapshots"] = [s for s in state["snapshots"] if s["id"] not in gone]
    fake.write(world.repository_id, state)
    result = await run_forget(world, T0 + timedelta(days=3), everything=True)
    assert (result.outcome, result.reason) == ("done", None), result
    assert result.detail["refused"] == {str(ids[1]): "copy_pinned"}
    assert result.detail["missing_cleared"] == 1
    rows = await copies(world)
    assert [rows[i].status for i in ids] == ["forgotten", "ok"]
    # Nothing left to settle but the pinned copy: refused as a whole.
    result = await run_forget(world, T0 + timedelta(days=3), everything=True)
    assert (result.outcome, result.reason) == ("refused", "copy_pinned"), result


async def test_unknown_snapshot_deleted_by_hand(world: World) -> None:
    await daily_copies(world, 1)
    fake = access(world)
    state = fake.state(world.repository_id)
    state["snapshots"].append(snap(hexid(9, "a"), T0, host="node-other"))
    fake.write(world.repository_id, state)
    await run_forget(world, T0 + timedelta(days=1))
    result = await run_forget(world, T0 + timedelta(days=1), unknown_ids={hexid(9, "a")})
    assert result.outcome == "done"
    remaining = {s["id"] for s in fake.state(world.repository_id)["snapshots"]}
    assert hexid(9, "a") not in remaining


async def test_unknown_delete_forgets_only_that_snapshot(world: World) -> None:
    """A delete of an unknown snapshot forgets that id alone, even when the current plan
    would forget copies (they wait for the next forget step)."""
    ids = await daily_copies(world, 5)
    async with world.sessions() as db:
        from ferryway_central.db.models_maintenance import RetentionPolicyRow

        db.add(
            RetentionPolicyRow(
                stack_id=world.stack_id,
                keep_last=1,
                daily=0,
                weekly=0,
                monthly=0,
                yearly=0,
                updated_by="system",
            )
        )
        await db.commit()
    fake = access(world)
    state = fake.state(world.repository_id)
    state["snapshots"].append(snap(hexid(9, "a"), T0, host="node-other"))
    fake.write(world.repository_id, state)
    before = {s["id"] for s in state["snapshots"]}
    result = await run_forget(world, T0 + timedelta(days=6), unknown_ids={hexid(9, "a")})
    assert result.outcome == "done"
    remaining = {s["id"] for s in fake.state(world.repository_id)["snapshots"]}
    assert remaining == before - {hexid(9, "a")}
    rows = await copies(world)
    assert all(rows[i].status == "ok" for i in ids)
    forgets = [c for c in fake.state(world.repository_id)["calls"] if c[0] == "forget"]
    assert forgets == [["forget", hexid(9, "a")]]


async def test_secrets_never_stored(world: World) -> None:
    """P17: restic text (which could carry a value) never reaches logs, audit or results."""
    await daily_copies(world, 3)
    fake = access(world)
    state = fake.state(world.repository_id)
    state["exit"] = {"forget": [1]}
    state["stderr"] = f"Fatal: {PASSWORD} services: app: image: example.test/app:1"
    fake.write(world.repository_id, state)
    async with world.sessions() as db:
        from ferryway_central.db.models_maintenance import RetentionPolicyRow

        db.add(
            RetentionPolicyRow(
                stack_id=world.stack_id,
                keep_last=1,
                daily=0,
                weekly=0,
                monthly=0,
                yearly=0,
                updated_by="system",
            )
        )
        op = Operation(
            type="forget",
            node_id=None,
            status="running",
            requested_by="system",
            deadline_at=T0,
            repository_id=world.repository_id,
        )
        db.add(op)
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=4), operation_id=op.id)
    assert result.outcome == "failed"
    async with world.sessions() as db:
        texts = [r.text for r in await db.scalars(select(OperationLog))]
        texts += [str(a.detail) for a in await db.scalars(select(AuditEntry))]
    texts.append(str(result.detail))
    assert texts and not any(PASSWORD in t or "services:" in t for t in texts)


# --- daily against one-shot ----------------------------------------------------------------


def _history(rng: random.Random) -> list[CopyRecord]:
    out: list[CopyRecord] = []
    start = datetime(2026, 1, 1, tzinfo=UTC)
    n = 0
    for day in range(200):
        if rng.random() < 0.15:
            continue  # a gap
        for _ in range(rng.choice([1, 1, 1, 2, 3])):
            n += 1
            at = start + timedelta(days=day, minutes=rng.randrange(0, 24 * 60))
            kind = CopyKind.PRE_RESTORE if rng.random() < 0.05 else CopyKind.SCHEDULED
            out.append(
                CopyRecord(
                    id=f"c{n:05d}",
                    created_at=at,
                    kind=kind,
                    complete=rng.random() > 0.1,
                    pinned=rng.random() < 0.02,
                )
            )
    return sorted(out, key=lambda c: (c.created_at, c.id))


@pytest.mark.parametrize("seed", range(50))
def test_daily_application_equals_one_plan(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data
    history = _history(rng)
    policy = RetentionPolicy(
        keep_last=rng.choice([0, 0, 2]),
        daily=rng.choice([3, 7]),
        weekly=rng.choice([0, 4]),
        monthly=rng.choice([0, 6]),
        yearly=rng.choice([0, 1]),
    )
    tz = ZoneInfo("Europe/Rome")
    end = history[-1].created_at + timedelta(hours=1)
    live: list[CopyRecord] = []
    day = history[0].created_at.date()
    i = 0
    while i < len(history):
        while i < len(history) and history[i].created_at.date() <= day:
            live.append(history[i])
            i += 1
        now = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(days=1)
        result = plan_retention(live, policy, now=min(now, end), tz=tz)
        live = [c for c in live if c.id in result.kept_ids]
        day += timedelta(days=1)
    final = plan_retention(live, policy, now=end, tz=tz)
    once = plan_retention(history, policy, now=end, tz=tz)
    assert final.kept_ids == once.kept_ids
