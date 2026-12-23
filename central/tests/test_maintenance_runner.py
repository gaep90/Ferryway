"""Stage 9 runner: window times (daylight saving), passes (waiting for rounds, merged windows,
late window, deadline), the two-layer repository lock and its refusals, startup recovery, the
after-round hook, expiry. A controlled clock drives everything."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import settings_store
from ferryway_central.db import engine as db_engine
from ferryway_central.db.models import Operation
from ferryway_central.db.models_destinations import DataGrant, Destination
from ferryway_central.db.models_maintenance import MaintenancePass, RepositoryCheckState
from ferryway_central.db.models_operations import BackupCopy, OperationStep, ResourceLock
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.ids import uuid7
from ferryway_central.maintenance import locks
from ferryway_central.maintenance import settings as ms
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance.service import MaintenanceError, MaintenanceService
from ferryway_central.recovery import hold
from tests.helpers import Clock, install_clock
from tests.maintenance_fixtures import (
    FakeAccess,
    Rounds,
    World,
    add_copy,
    add_stack,
    drain,
    hexid,
    make_world,
    snap,
)

ROME = "Europe/Rome"


@pytest.fixture
def clk(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = install_clock(monkeypatch)
    c.now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # a Saturday
    return c


@pytest.fixture
async def world(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path, clk: Clock
) -> World:
    w = await make_world(session_factory, FakeAccess(tmp_path))
    w.runtime.rounds_gate = Rounds()
    async with w.sessions() as db:
        await settings_store.set_value(db, settings_store.TIMEZONE, ROME)
        await db.commit()
    return w


def service(world: World, running_since: datetime | None = None) -> MaintenanceService:
    svc = MaintenanceService(world.runtime, running_since=running_since)  # type: ignore[arg-type]
    world.runtime.maintenance = svc
    return svc


async def passes(world: World) -> list[MaintenancePass]:
    async with world.sessions() as db:
        return list(await db.scalars(select(MaintenancePass).order_by(MaintenancePass.created_at)))


async def ops(world: World, type_: str | None = None) -> list[Operation]:
    async with world.sessions() as db:
        query = select(Operation).where(Operation.node_id.is_(None)).order_by(Operation.id)
        if type_:
            query = query.where(Operation.type == type_)
        return list(await db.scalars(query))


# --- window times ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # Clocks jump forward on 29 Mar: 02:30 does not exist, the window runs at 03:00 CEST.
        (datetime(2026, 3, 28, 12, 0, tzinfo=UTC), datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
        # Clocks go back on 25 Oct: 02:30 happens twice, the window runs once, the first time.
        (datetime(2026, 10, 24, 12, 0, tzinfo=UTC), datetime(2026, 10, 25, 0, 30, tzinfo=UTC)),
        (datetime(2026, 10, 25, 0, 31, tzinfo=UTC), datetime(2026, 11, 1, 1, 30, tzinfo=UTC)),
    ],
)
async def test_window_at_daylight_saving_changes(
    world: World, now: datetime, expected: datetime
) -> None:
    async with world.sessions() as db:
        await settings_store.set_value(db, ms.WINDOW, ms.WindowSetting(weekday=6, at="02:30"))
        await db.commit()
    assert await service(world).next_window_at(now) == expected


async def test_default_window_is_sunday_five(world: World) -> None:
    assert await service(world).next_window_at() == datetime(2026, 11, 29, 4, 0, tzinfo=UTC)


# --- passes ------------------------------------------------------------------------------


async def test_window_opens_a_pass_that_waits_for_rounds(world: World, clk: Clock) -> None:
    svc = service(world)
    await svc.tick()  # first tick: nothing before now is reported
    assert await passes(world) == []
    rounds: Rounds = world.runtime.rounds_gate
    rounds.running = True
    clk.now = datetime(2026, 11, 29, 4, 0, 30, tzinfo=UTC)
    await svc.tick()
    (row,) = await passes(world)
    assert (row.trigger, row.state) == ("window", "waiting_for_rounds")
    clk.advance(minutes=5)
    await svc.tick()
    assert (await passes(world))[0].state == "waiting_for_rounds"
    rounds.running = False
    await svc.tick()
    (row,) = await passes(world)
    assert row.state == "running" and row.total == 1
    parents = await ops(world, "maintenance")
    children = [o for o in await ops(world) if o.parent_id == parents[0].id]
    assert sorted(o.type for o in children) == ["check", "forget", "prune"]
    await drain(svc)
    (row,) = await passes(world)
    assert (row.state, row.done, row.failed, row.skipped) == ("done", 1, 0, 0)
    assert {o.status for o in await ops(world)} == {"succeeded"}
    async with world.sessions() as db:
        assert list(await db.scalars(select(ResourceLock))) == []
    assert not LOCKS.in_maintenance(world.repository_id)


async def test_window_during_a_pass_is_merged(world: World, clk: Clock) -> None:
    svc = service(world)
    first, new = await svc.open_pass(ms_trigger("window"), clk.now)
    second, again = await svc.open_pass(ms_trigger("window"), clk.now)
    assert new and not again and first == second
    assert (await passes(world))[0].merged_windows == 1


def ms_trigger(value: str):  # type: ignore[no-untyped-def]
    from ferryway_central.db.models_maintenance import PassTrigger

    return PassTrigger(value)


async def test_missed_window_runs_late_once(world: World, clk: Clock) -> None:
    async with world.sessions() as db:
        await settings_store.set_value(
            db, ms.CHECKED_UNTIL, datetime(2026, 11, 27, 0, 0, tzinfo=UTC)
        )
        await db.commit()
    clk.now = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)  # the central was off on Sunday
    svc = service(world, running_since=clk.now)
    await svc.tick()
    assert await passes(world) == []
    clk.advance(minutes=10)
    await svc.tick()
    (row,) = await passes(world)
    assert (row.trigger, row.window_at) == ("late", datetime(2026, 11, 29, 4, 0, tzinfo=UTC))
    await drain(svc)
    clk.advance(minutes=10)
    await svc.tick()
    assert len(await passes(world)) == 1


async def test_window_missed_long_ago_is_not_run(world: World, clk: Clock) -> None:
    async with world.sessions() as db:
        await settings_store.set_value(db, ms.CHECKED_UNTIL, datetime(2026, 11, 1, tzinfo=UTC))
        await db.commit()
    clk.now = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)  # newest missed: 22 Nov, 6 days ago
    svc = service(world, running_since=clk.now)
    await svc.tick()
    clk.advance(minutes=11)
    await svc.tick()
    assert await passes(world) == []


async def test_busy_repository_is_deferred_until_the_deadline(world: World, clk: Clock) -> None:
    await add_copy(world, clk.now - timedelta(days=1), data_id=hexid(1, "d"))
    async with world.sessions() as db:
        backup = Operation(
            type="backup",
            node_id=world.node_id,
            stack_id=world.stack_id,
            status="running",
            requested_by="system",
            deadline_at=clk.now + timedelta(hours=1),
            repository_id=world.repository_id,
        )
        db.add(backup)
        await db.flush()
        db.add(
            ResourceLock(
                resource_type="repository",
                resource_id=world.repository_id,
                operation_id=backup.id,
                mode="shared",
            )
        )
        await db.commit()
    svc = service(world)
    pass_id = await svc.run_now("system")
    await drain(svc)
    (row,) = await passes(world)
    assert row.state == "running"
    parent = (await ops(world, "maintenance"))[0]
    assert parent.status == "pending" and parent.detail == "waiting: busy"
    clk.advance(minutes=11)
    await drain(svc)  # deferred a second time: still one deferred job
    clk.advance(hours=25)
    await drain(svc)
    (row,) = await passes(world)
    assert row.id == pass_id and (row.state, row.skipped, row.deferred) == ("incomplete", 1, 1)
    parent = (await ops(world, "maintenance"))[0]
    assert (parent.status, parent.failure_reason) == ("skipped", "busy")


# --- locks -------------------------------------------------------------------------------


async def _try(world: World) -> str | None:
    async with world.sessions() as db:
        op = Operation(
            type="forget",
            node_id=None,
            status="pending",
            requested_by="system",
            deadline_at=datetime(2026, 12, 1, tzinfo=UTC),
            repository_id=world.repository_id,
        )
        db.add(op)
        await db.commit()
    try:
        async with locks.hold(world.runtime, world.repository_id, op.id):  # type: ignore[arg-type]
            async with world.sessions() as db:
                held = list(await db.scalars(select(ResourceLock)))
            assert [(lk.mode, lk.operation_id) for lk in held if lk.operation_id == op.id] == [
                ("exclusive", op.id)
            ]
            assert LOCKS.in_maintenance(world.repository_id)
    except locks.BusyError as err:
        return err.reason
    assert not LOCKS.in_maintenance(world.repository_id)
    return None


async def _op(world: World, status: str, type_: str = "backup") -> UUID:
    async with world.sessions() as db:
        op = Operation(
            type=type_,
            node_id=world.node_id,
            stack_id=world.stack_id,
            status=status,
            requested_by="system",
            deadline_at=datetime(2026, 12, 1, tzinfo=UTC),
            repository_id=world.repository_id,
        )
        db.add(op)
        await db.commit()
        return op.id


async def test_lock_refused_while_a_backup_holds_its_shared_lock(world: World) -> None:
    assert await _try(world) is None
    # Pending (being prepared): only the shared row refuses, no operation is in flight.
    op_id = await _op(world, "pending")
    assert await _try(world) is None
    async with world.sessions() as db:
        db.add(
            ResourceLock(
                resource_type="repository",
                resource_id=world.repository_id,
                operation_id=op_id,
                mode="shared",
            )
        )
        await db.commit()
    assert await _try(world) == "busy"
    assert not LOCKS.in_maintenance(world.repository_id)


async def test_sqlite_writer_waiting_for_the_guard_defers_maintenance(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite: a backup start holds its write transaction and waits for the stage 5 guard that
    maintenance holds; maintenance's own transaction then times out. That is "busy" (the job is
    deferred), never a failure."""
    original = world.runtime.session_factory
    bind = original.kw["bind"]
    if bind.dialect.name != "sqlite":
        pytest.skip("SQLite only: PostgreSQL waits on the row lock instead")
    monkeypatch.setattr(db_engine, "SQLITE_BUSY_TIMEOUT_MS", 200)
    fast = db_engine.create_engine(bind.url.render_as_string(hide_password=False))
    try:
        world.runtime.session_factory = async_sessionmaker(fast, expire_on_commit=False)
        async with original() as other:
            await other.execute(text("SELECT 1"))  # BEGIN IMMEDIATE: the write lock is held
            with pytest.raises(locks.BusyError) as err:
                async with locks.hold(world.runtime, world.repository_id, uuid7()):  # type: ignore[arg-type]
                    pass
            await other.rollback()
        assert err.value.reason == "busy"
        assert not LOCKS.in_maintenance(world.repository_id)
    finally:
        world.runtime.session_factory = original
        await fast.dispose()


async def test_lock_refused_while_a_restore_parent_holds_its_shared_lock(world: World) -> None:
    op_id = await _op(world, "running", type_="restore")
    async with world.sessions() as db:
        lock = ResourceLock(
            resource_type="repository",
            resource_id=world.repository_id,
            operation_id=op_id,
            mode="shared",
        )
        db.add(lock)
        await db.commit()
    assert await _try(world) == "busy"
    async with world.sessions() as db:
        await db.delete(await db.get(ResourceLock, lock.id))
        await db.commit()
    # Waiting for Portainer with its locks released: maintenance may run.
    assert await _try(world) is None


async def test_lock_refused_while_a_grant_is_in_use(world: World, clk: Clock) -> None:
    op_id = await _op(world, "sent")
    async with world.sessions() as db:
        db.add(
            DataGrant(
                operation_id=op_id,
                node_id=world.node_id,
                repository_id=world.repository_id,
                mode="write",
                expires_at=clk.now + timedelta(hours=1),
            )
        )
        await db.commit()
    assert await _try(world) == "busy"


async def test_lock_refused_while_an_outcome_is_unknown(world: World) -> None:
    await _op(world, "unknown")
    assert await _try(world) == "outcome_unknown"


async def test_lock_refused_while_the_central_writes_metadata(world: World) -> None:
    async with LOCKS.central_writer(world.repository_id):
        assert await _try(world) == "busy"
    assert await _try(world) is None


# --- recovery, after round, expiry ---------------------------------------------------------


async def test_startup_recovery(world: World, clk: Clock) -> None:
    svc = service(world)
    await svc.run_now("system")
    async with world.sessions() as db:
        parent = await db.scalar(select(Operation).where(Operation.type == "maintenance"))
        assert parent is not None
        parent.status = "running"
        db.add(
            ResourceLock(
                resource_type="repository",
                resource_id=world.repository_id,
                operation_id=parent.id,
                mode="exclusive",
            )
        )
        await db.commit()
    fresh = service(world)
    assert await fresh.recover() == 4
    by_type = {o.type: o for o in await ops(world)}
    assert (by_type["maintenance"].status, by_type["maintenance"].failure_reason) == (
        "failed",
        "interrupted",
    )
    assert by_type["forget"].status == "skipped"
    async with world.sessions() as db:
        assert list(await db.scalars(select(ResourceLock))) == []
        state = await db.get(RepositoryCheckState, st.repository_target(world.repository_id))
    assert state is not None and state.unlock_needed
    assert (await passes(world))[0].state == "incomplete"


async def test_manual_pass_is_recorded_as_its_requester(world: World, clk: Clock) -> None:
    svc = service(world)
    pass_id = await svc.run_now("admin-example")
    async with world.sessions() as db:
        row = await db.get(MaintenancePass, pass_id)
        assert row is not None and row.requested_by == "admin-example"
    assert {o.requested_by for o in await ops(world)} == {"admin-example"}


async def test_a_window_job_waiting_for_a_round_does_not_block_manual_jobs(
    world: World, clk: Clock
) -> None:
    await add_copy(world, clk.now - timedelta(days=1), data_id=hexid(1, "d"))
    svc = service(world)
    await svc.run_now("system")
    rounds: Rounds = world.runtime.rounds_gate
    rounds.running = True  # a round started after the pass did
    await svc.request_check(world.repository_id, "system", read_all=False)
    assert await drain(svc, "heavy") == 1
    (check_op,) = [o for o in await ops(world, "check") if o.parent_id is None]
    assert check_op.status == "succeeded"
    assert (await ops(world, "maintenance"))[0].status == "pending"
    rounds.running = False
    assert await drain(svc, "heavy") == 1
    assert (await ops(world, "maintenance"))[0].status == "succeeded"


async def _hold(world: World, on: bool) -> None:
    async with world.sessions() as db:
        if on:
            created = datetime(2026, 11, 27, tzinfo=UTC)
            value = hold.initial_value(snapshot_id="ab" * 32, catalog_created_at=created)
            await settings_store.set_value(db, hold.HOLD, value)
        else:
            await hold.release(db)
        await db.commit()


async def test_recovery_hold_suspends_forget_prune_and_the_window(world: World, clk: Clock) -> None:
    """Owner decision of 11 Dec (stage 11, Resolved 22): after a restore from the catalog,
    forget, prune and checks wait until an administrator confirms that the old central is off.
    A forget or check queued before is deferred (skipped at its give-up time), an open pass
    waits, a check asked by hand is refused (it may remove restic locks)."""
    await add_copy(world, clk.now - timedelta(days=1), data_id=hexid(1, "d"))
    svc = service(world)
    await svc.tick()
    queued = await svc.request_forget(world.repository_id, "system")
    queued_check = await svc.request_check(world.repository_id, "admin-example", read_all=False)
    await _hold(world, True)
    with pytest.raises(MaintenanceError) as err:
        await svc.request_forget(world.repository_id, "admin-example", reason="apply")
    assert (err.value.code, err.value.status) == ("recovery_hold", 409)
    with pytest.raises(MaintenanceError) as err:
        await svc.request_prune(world.repository_id, "admin-example", force=False)
    assert err.value.code == "recovery_hold"
    with pytest.raises(MaintenanceError) as err:
        await svc.run_now("admin-example")
    assert err.value.code == "recovery_hold"
    with pytest.raises(MaintenanceError) as err:
        await svc.request_check(world.repository_id, "admin-example", read_all=False)
    assert err.value.code == "recovery_hold"
    await drain(svc)
    (forget_op,) = await ops(world, "forget")
    assert (forget_op.id, forget_op.status) == (queued.operation_id, "pending")
    assert forget_op.detail == "waiting: recovery_hold"
    (check_op,) = await ops(world, "check")
    assert (check_op.id, check_op.status) == (queued_check.operation_id, "pending")

    clk.now = datetime(2026, 11, 29, 4, 0, 30, tzinfo=UTC)  # the window
    await svc.tick()
    clk.advance(minutes=20)
    await svc.tick()
    await drain(svc)
    (row,) = await passes(world)
    assert row.state == "waiting_for_rounds" and await ops(world, "maintenance") == []
    (forget_op,) = await ops(world, "forget")
    assert (forget_op.status, forget_op.failure_reason) == ("skipped", "recovery_hold")
    (check_op,) = await ops(world, "check")
    assert (check_op.status, check_op.failure_reason) == ("skipped", "recovery_hold")

    await _hold(world, False)
    await svc.tick()
    await drain(svc)
    (row,) = await passes(world)
    assert (row.state, row.done) == ("done", 1)
    children = [o for o in await ops(world) if o.parent_id is not None]
    assert sorted((o.type, o.status) for o in children) == [
        ("check", "succeeded"),
        ("forget", "succeeded"),
        ("prune", "skipped"),  # nothing was forgotten
    ]


async def test_after_round_reuses_a_queued_forget(world: World, clk: Clock) -> None:
    svc = service(world)
    first = await svc.request_forget(world.repository_id, "system", reason="round")
    first.settled.set()  # as if deferred: after_round must not wait for it
    await svc.after_round([world.stack_id])
    assert len(await ops(world, "forget")) == 1
    # A delete by hand is other work: the round queues its own forget.
    svc2 = service(world)
    await svc2.request_forget(world.repository_id, "system", only={uuid7()})
    assert svc2._queued_forget(world.repository_id) is None


async def test_after_round_tries_a_deferred_forget_again_at_once(world: World, clk: Clock) -> None:
    """A round's forget met an open migration and was put off by 10 minutes; the migration ends
    and asks for one: it does not wait for the rest of them (e2e of 23 Dec)."""
    svc = service(world)
    job = await svc.request_forget(world.repository_id, "system", reason="round")
    svc._jobs[job.lane].remove(job)
    await svc._defer(job, "busy")
    assert job.not_before is not None and job.not_before > clk.now
    await svc.after_round([world.stack_id])
    await drain(svc)
    (op,) = await ops(world, "forget")
    assert op.status == "succeeded"


async def test_after_round_forgets_and_returns(world: World, clk: Clock) -> None:
    svc = service(world)
    await svc.start()
    try:
        await svc.after_round([world.stack_id])
    finally:
        await svc.close()
    (op,) = await ops(world, "forget")
    assert op.status == "succeeded" and op.params is not None and op.params["trigger"] == "round"


async def test_stage8_after_run_hook_forgets_before_the_catalog_copy(
    world: World, clk: Clock
) -> None:
    """The lifespan's wiring: ``schedule.hooks.for_stacks(after_round)`` in stage 8's registry
    takes the run's copied stacks, and its forget has settled when the catalog hook (a
    service hook, run after the registry ones) starts."""
    from ferryway_central.schedule import hooks
    from ferryway_central.schedule.finish import FinishedRun

    svc = service(world)
    seen: list[str] = []

    async def catalog(_done: FinishedRun) -> None:
        seen.extend(o.status for o in await ops(world, "forget"))

    forget = hooks.for_stacks(svc.after_round)
    hooks.after_run(forget)
    await svc.start()
    try:
        done = FinishedRun(uuid7(), uuid7(), "succeeded", (world.stack_id,))
        for hook in (*hooks.registered(), catalog):  # the order of ``run_hooks``
            await hook(done)
    finally:
        hooks.remove(forget)
        await svc.close()
    assert seen == ["succeeded"]
    (op,) = await ops(world, "forget")
    assert op.requested_by == "system" and op.repository_id == world.repository_id


async def test_history_expires_after_180_days(world: World, clk: Clock) -> None:
    copy_id, _ = await add_copy(world, clk.now - timedelta(days=400), data_id=hexid(1, "d"))
    async with world.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        copy.status = "forgotten"
        copy.forgotten_at = clk.now - timedelta(days=181)
        await db.commit()
    counts = await service(world).purge()
    assert counts["copies"] == 1


async def test_destination_changes_expire_after_180_days(world: World, clk: Clock) -> None:
    """Like the other central operations: ended over 180 days ago, with its steps and logs;
    a recent or still open change stays."""
    from ferryway_central.db.models_operations import OperationLog, OperationStep
    from ferryway_central.moves.service import TYPE_CHANGE

    def change(status: str, ended_days_ago: int | None) -> Operation:
        return Operation(
            type=TYPE_CHANGE,
            node_id=None,
            stack_id=world.stack_id,
            status=status,
            requested_by="test",
            params={"mode": "move"},
            deadline_at=clk.now,
            repository_id=world.repository_id,
            created_at=clk.now - timedelta(days=200),
            finished_at=(
                None if ended_days_ago is None else clk.now - timedelta(days=ended_days_ago)
            ),
        )

    old, recent, running = change("succeeded", 181), change("failed", 179), change("running", None)
    async with world.sessions() as db:
        db.add_all([old, recent, running])
        await db.flush()
        db.add(OperationStep(operation_id=old.id, name="copy", position=1, state="done"))
        db.add(OperationLog(operation_id=old.id, seq=1, at=clk.now, level="info", text="copied"))
        await db.commit()
    counts = await service(world).purge()
    assert counts["operations"] == 1
    assert {o.id for o in await ops(world, TYPE_CHANGE)} == {recent.id, running.id}
    async with world.sessions() as db:
        step = select(OperationStep).where(OperationStep.operation_id == old.id)
        line = select(OperationLog).where(OperationLog.operation_id == old.id)
        assert not list(await db.scalars(step)) and not list(await db.scalars(line))


async def test_pass_with_lanes_running_and_several_repositories(world: World, clk: Clock) -> None:
    """The jobs of a pass reach the lanes only after their operations are committed."""
    for name in ("second", "third"):
        await add_stack(world, name)
    async with world.sessions() as db:
        await settings_store.set_value(db, ms.PARALLEL, 2)
        await db.commit()
    svc = service(world)
    await svc.start()
    try:
        pass_id = await svc.run_now("system")
        for _ in range(200):
            rows = await passes(world)
            if rows and rows[0].state not in ("waiting_for_rounds", "running"):
                break
            await asyncio.sleep(0.05)
    finally:
        await svc.close()
    (row,) = await passes(world)
    assert row.id == pass_id and (row.state, row.total, row.done) == ("done", 3, 3)
    assert {o.status for o in await ops(world)} == {"succeeded"}


async def test_old_copies_job_fails_instead_of_waiting(world: World, clk: Clock) -> None:
    """Deleting the copies on an old destination (owner decision of 15 Dec) is asked while the
    repository is free: a repository busy, or the recovery hold set, when the job starts ends
    it ``failed`` with nothing deleted and nothing queued again."""
    copy_id, _ = await add_copy(world, clk.now - timedelta(days=1), data_id=hexid(1, "d"))
    svc = service(world)
    job = await svc.request_old_copies(world.repository_id, "admin-example")
    async with world.sessions() as db:
        backup = Operation(
            type="backup",
            node_id=world.node_id,
            stack_id=world.stack_id,
            status="running",
            requested_by="system",
            deadline_at=clk.now + timedelta(hours=1),
            repository_id=world.repository_id,
        )
        db.add(backup)
        await db.flush()
        lock = ResourceLock(
            resource_type="repository",
            resource_id=world.repository_id,
            operation_id=backup.id,
            mode="shared",
        )
        db.add(lock)
        await db.commit()
        backup_id = backup.id
    assert await drain(svc) == 1
    assert await drain(svc) == 0  # not deferred
    (op,) = await ops(world, "forget")
    assert (op.id, op.status, op.failure_reason) == (job.operation_id, "failed", "busy")
    assert op.params["trigger"] == "old_copies"
    async with world.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None and copy.status == "ok"
        # The backup ends: the repository is free, then the hold is set before the job runs.
        await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == backup_id))
        finished = await db.get(Operation, backup_id)
        assert finished is not None
        finished.status = "succeeded"
        await db.commit()
    second = await svc.request_old_copies(world.repository_id, "admin-example")
    await _hold(world, True)
    assert await drain(svc) == 1
    assert await drain(svc) == 0
    ops_now = {o.id: o for o in await ops(world, "forget")}
    assert (ops_now[second.operation_id].status, ops_now[second.operation_id].failure_reason) == (
        "failed",
        "recovery_hold",
    )


async def test_old_copies_job_never_runs_restic_on_a_disabled_or_failing_destination(
    world: World, clk: Clock
) -> None:
    """The old destination disabled (or failing) after the request: the job ends ``failed``
    before rclone or restic starts, the copies untouched."""
    copy_id, _ = await add_copy(world, clk.now - timedelta(days=1), data_id=hexid(1, "d"))
    svc = service(world)
    for enabled, status, reason in (
        (False, "disabled", "destination_disabled"),
        (True, "failing", "destination_failing"),
    ):
        job = await svc.request_old_copies(world.repository_id, "admin-example")
        async with world.sessions() as db:
            destination = await db.get(Destination, world.destination_id)
            assert destination is not None
            destination.enabled, destination.status = enabled, status
            await db.commit()
        assert await drain(svc) == 1
        ops_now = {o.id: o for o in await ops(world, "forget")}
        op = ops_now[job.operation_id]
        assert (op.status, op.failure_reason) == ("failed", reason)
    async with world.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None and copy.status == "ok"
    access = world.runtime.maintenance_access
    assert isinstance(access, FakeAccess)
    assert not access.state(world.repository_id).get("calls")


async def test_old_copies_request_on_a_repository_removed_meanwhile(
    world: World, clk: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A "Remove from catalog" committed between the API's checks and the creation of the
    operation: ``not_found`` and nothing created (the API's code, spent in that transaction,
    stays unspent)."""
    svc = service(world)
    gone = uuid7()

    async def info(repository_id: UUID) -> tuple[UUID, UUID]:
        return world.stack_id, world.destination_id

    monkeypatch.setattr(svc, "_repository_info", info)

    async def on_created(db: AsyncSession) -> None:
        return None

    with pytest.raises(MaintenanceError) as err:
        await svc.request_old_copies(gone, "admin-example", on_created=on_created)
    assert (err.value.code, err.value.status) == ("not_found", 404)
    assert await ops(world, "forget") == []
    assert await drain(svc) == 0


async def _steps(world: World, op_id: UUID) -> list[tuple[str, str, str | None]]:
    async with world.sessions() as db:
        rows = await db.scalars(
            select(OperationStep)
            .where(OperationStep.operation_id == op_id)
            .order_by(OperationStep.position)
        )
        return [(r.name, r.state, r.message) for r in rows]


def _list_only(world: World, at: datetime, *ids: str) -> FakeAccess:
    access = world.runtime.maintenance_access
    assert isinstance(access, FakeAccess)
    state = access.state(world.repository_id)
    state["snapshots"] = [snap(i, at, host=str(world.node_id)) for i in ids]
    access.write(world.repository_id, state)
    return access


async def test_old_copies_space_waits_for_a_check_on_a_repository_to_verify(
    world: World, clk: Clock
) -> None:
    """A copy the repository no longer lists makes it "to verify": the copies go, the prune is
    skipped and the step says the space waits for a check that passes."""
    at = clk.now - timedelta(days=1)
    listed, _ = await add_copy(world, at, data_id=hexid(1, "d"))
    gone, _ = await add_copy(world, at + timedelta(hours=1), data_id=hexid(2, "d"))
    _list_only(world, at, hexid(1, "d"))
    svc = service(world)
    job = await svc.request_old_copies(world.repository_id, "admin-example")
    assert await drain(svc) == 1
    (op,) = await ops(world, "forget")
    assert (op.id, op.status, op.warnings) == (job.operation_id, "succeeded", 1)
    assert op.result["prune"] == "skipped"
    assert await _steps(world, op.id) == [
        ("forget", "done", "old_copies_deleted:2"),
        ("prune", "skipped", "old_copies_space_after_check"),
    ]
    async with world.sessions() as db:
        assert {i: (await db.get(BackupCopy, i)).status for i in (listed, gone)} == {  # type: ignore[union-attr]
            listed: "forgotten",
            gone: "forgotten",
        }


async def test_old_copies_stopped_halfway_fail_then_a_new_request_finishes(
    world: World, clk: Clock
) -> None:
    """The listing after the forget fails: the operation fails and nothing is pruned; the
    copies stay chosen for removal and a new request finishes them."""
    at = clk.now - timedelta(days=1)
    copy_id, _ = await add_copy(world, at, data_id=hexid(1, "d"))
    access = _list_only(world, at, hexid(1, "d"))
    state = access.state(world.repository_id)
    state["exit"] = {"snapshots": [0, 1]}
    access.write(world.repository_id, state)
    svc = service(world)
    first = await svc.request_old_copies(world.repository_id, "admin-example")
    assert await drain(svc) == 1
    (op,) = await ops(world, "forget")
    assert (op.id, op.status, op.failure_reason) == (first.operation_id, "failed", "unreachable")
    assert [(n, s) for n, s, _m in await _steps(world, op.id)] == [
        ("forget", "failed"),
        ("prune", "skipped"),
    ]
    async with world.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None and copy.status == "forget_pending"
    second = await svc.request_old_copies(world.repository_id, "admin-example")
    assert await drain(svc) == 1
    done = {o.id: o for o in await ops(world, "forget")}[second.operation_id]
    assert done.status == "succeeded"
    assert (await _steps(world, done.id))[0] == ("forget", "done", "old_copies_deleted:1")
    async with world.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None and copy.status == "forgotten"
