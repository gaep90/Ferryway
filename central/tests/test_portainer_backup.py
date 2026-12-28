"""The backup of Portainer's configuration: runs, schedule, retention, failures, and the order
with migrations and restores (docs/dev/phase2-portainer-design.md, Part 2)."""

import asyncio
import hashlib
import logging
import stat
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central import settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Node, Operation, PortainerInstance, Stack
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_maintenance import MaintenancePass, RepositoryCheckState
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_portainer_backup import (
    PortainerBackup,
    PortainerBackupSettings,
    PortainerBackupTrigger,
)
from ferryway_central.maintenance.service import MaintenanceService
from ferryway_central.maintenance.settings import RETENTION_DEFAULT, PolicyCounts
from ferryway_central.notify.maintenance_hooks import AlertMaintenanceHooks
from ferryway_central.notify.service import build_message
from ferryway_central.portainer import archive
from ferryway_central.portainer import backup as pb
from ferryway_central.portainer.client import PortainerError
from ferryway_central.recovery import catalog_format, hold
from ferryway_central.recovery.restic import ResticError, WrongPasswordError
from tests.helpers import Clock, install_clock
from tests.portainer_backup_fixtures import World, make_world
from tests.recovery_fixtures import (
    RESTIC,
    needs_restic,
    registry_reset,  # noqa: F401 - fixture
    restic_on_path,  # noqa: F401 - fixture
)
from tests.secrets_fixtures import PORTAINER_ENV_SECRET

MakeWorld = Callable[..., Coroutine[Any, Any, World]]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = install_clock(monkeypatch)
    c.now = c.now.replace(hour=12, minute=0, second=1)
    return c


@pytest.fixture
async def make(
    migrated: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    registry_reset: None,  # noqa: F811
    clock: Clock,
) -> AsyncIterator[MakeWorld]:
    made: list[World] = []

    async def build(**options: Any) -> World:
        w = await make_world(migrated, session_factory, tmp_path, **options)
        made.append(w)
        return w

    yield build
    for w in made:
        await w.service.close()


def spooled(w: World) -> list[Path]:
    return list(w.service.spool.iterdir())


# --- one run --------------------------------------------------------------------------------------


@needs_restic
async def test_a_run_writes_portainers_archive_to_the_repository_of_the_instance(
    make: MakeWorld, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    w = await make(restic_binary=RESTIC)
    op = await w.back_up()
    assert (op.status, op.type, op.node_id) == ("succeeded", "portainer.backup", None)
    [copy] = await w.copies()
    made = w.fake.backup.archive
    assert (copy.status, copy.trigger, copy.run_id) == ("ok", "manual", op.id)
    assert (copy.size_bytes, copy.sha256) == (len(made), hashlib.sha256(made).hexdigest())
    assert (copy.instance_name, copy.portainer_version) == ("portainer-example", "2.45.5")
    assert (tmp_path / "destination-0/ferryway/portainer" / str(w.instance_id) / "config").is_file()
    # What comes back is Portainer's archive, byte by byte, and opens with the derived password.
    back = tmp_path / "back"
    with back.open("wb") as to:
        assert copy.snapshot_id is not None
        await w.service.restic(w.instance_id, w.accesses[0]).dump_to(
            copy.snapshot_id, f"/{pb.FILENAME}", to
        )
    assert back.read_bytes() == made
    assert w.runtime.keys is not None
    password = w.runtime.keys.portainer_backup_password(w.instance_id)
    archive.check(back, password)
    assert spooled(w) == [] and await w.alerts() == []
    # A value of a stack is nowhere in clear, the password neither.
    for path in [*tmp_path.rglob("*")]:
        if path.is_file():
            assert PORTAINER_ENV_SECRET.encode() not in path.read_bytes(), path
            assert password.encode() not in path.read_bytes(), path
    assert PORTAINER_ENV_SECRET not in caplog.text and password not in caplog.text


async def test_the_spool_is_private_and_swept_at_start(make: MakeWorld) -> None:
    w = await make()
    assert stat.S_IMODE(w.service.spool.stat().st_mode) == 0o700
    gate = w.fake.backup.backup_gate = asyncio.Event()
    running = asyncio.create_task(w.back_up())
    while not w.fake.backup.backup_running:
        await asyncio.sleep(0)
    [file] = spooled(w)
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    gate.set()
    await running
    (w.service.spool / "left.archive").write_bytes(b"left by a central that stopped")
    await w.service.recover()
    assert spooled(w) == []


async def test_every_destination_gets_the_same_archive(make: MakeWorld) -> None:
    w = await make(destinations=2)
    await w.back_up()
    first, second = await w.copies()
    assert first.run_id == second.run_id and first.sha256 == second.sha256
    assert w.fake.backup.backups == 1
    assert [len(w.repository(i).snapshots) for i in (0, 1)] == [1, 1]


async def test_an_archive_without_its_database_is_asked_for_once_more(make: MakeWorld) -> None:
    w = await make()
    w.fake.backup.backup_modes = ["no_database"]
    assert (await w.back_up()).status == "succeeded"
    assert w.fake.backup.backups == 2 and await w.alerts() == []
    w.fake.backup.backup_modes = ["no_database", "no_database"]
    op = await w.back_up()
    assert (op.status, op.failure_reason) == ("failed", "archive_incomplete")
    assert w.fake.backup.backups == 4 and len(w.repository().snapshots) == 1
    assert await w.alerts() == [(f"portainer:{w.instance_id}", "archive_incomplete")]


async def test_an_archive_of_an_unknown_format_is_kept_and_told(make: MakeWorld) -> None:
    w = await make()
    w.fake.backup.backup_modes = ["fips"]
    op = await w.back_up()
    assert (op.status, op.warnings) == ("succeeded", 1)
    assert [c.status for c in await w.copies()] == ["unchecked"]
    assert await w.alerts() == [(f"portainer:{w.instance_id}", "archive_unknown_format")]


async def test_a_clear_archive_is_never_written(make: MakeWorld) -> None:
    w = await make()
    w.fake.backup.backup_modes = ["clear"]
    assert (await w.back_up()).status == "failed"
    assert not w.repository().snapshots and not w.repository().exists and spooled(w) == []


@pytest.mark.parametrize(
    ("mode", "code"), [("401", "key_refused"), ("408", "timeout"), ("cut", "unreachable")]
)
async def test_without_an_archive_one_alert_and_one_audit_entry(
    make: MakeWorld, mode: str, code: str
) -> None:
    w = await make(destinations=2)
    w.fake.backup.backup_modes = [mode, mode]
    op = await w.back_up()
    assert (op.status, op.failure_reason) == ("failed", code)
    await w.back_up()
    assert [(c.status, c.failure_code) for c in await w.copies()] == [("failed", code)] * 2
    assert await w.alerts() == [(f"portainer:{w.instance_id}", code)]
    # One entry per destination, not one per try.
    assert await w.audited() == [("portainer_backup.failed", code)] * 2
    await w.back_up()
    assert [c.status for c in await w.copies()] == ["ok", "ok"] and await w.alerts() == []


async def test_a_destination_that_fails_does_not_stop_the_others(make: MakeWorld) -> None:
    w = await make(destinations=2)
    w.repository(0).failure = ResticError("connection refused", exit_code=1)
    op = await w.back_up()
    assert (op.status, op.failure_reason) == ("failed", "destination_unreachable")
    key = f"portainer:{w.instance_id}:{w.destinations[0]}"
    assert await w.alerts() == [(key, "destination_unreachable")]
    assert {c.destination_id: c.status for c in await w.copies()} == {
        w.destinations[0]: "failed",
        w.destinations[1]: "ok",
    }
    w.repository(0).failure = None
    await w.back_up()
    assert await w.alerts() == []


async def test_another_password_is_told_as_the_master_key(make: MakeWorld) -> None:
    w = await make()
    w.repository().failure = WrongPasswordError("wrong password", exit_code=12)
    assert (await w.back_up()).failure_reason == "master_key_wrong"


async def test_a_repository_that_vanished_is_not_started_again_by_itself(make: MakeWorld) -> None:
    w = await make()
    await w.back_up()
    w.repositories[str(w.destinations[0])] = pb_repo = type(w.repository())()
    assert (await w.back_up()).failure_reason == "repository_missing"
    assert not pb_repo.exists
    assert (await w.back_up(recreate=w.destinations[0])).status == "succeeded"
    assert pb_repo.made == 1 and len(pb_repo.snapshots) == 1


async def test_a_lock_left_behind_is_removed(make: MakeWorld) -> None:
    w = await make()
    w.repository().locked = True
    assert (await w.back_up()).status == "succeeded"


async def test_an_archive_over_the_limit_is_refused(make: MakeWorld) -> None:
    w = await make(limits=pb.Limits(size=100, gap=timedelta(0), again=timedelta(0)))
    assert (await w.back_up()).failure_reason == "archive_too_large"
    assert spooled(w) == []


async def test_an_unexpected_error_is_told_and_tried_again(
    make: MakeWorld,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    w = await make()
    await tick(w)

    def broken(*_args: Any) -> None:
        raise RuntimeError("invented " + PORTAINER_ENV_SECRET)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "check", broken)
        op = await w.back_up()
    assert (op.status, op.failure_reason) == ("failed", "backup_failed")
    assert await w.alerts() == [(f"portainer:{w.instance_id}", "backup_failed")]
    assert spooled(w) == []
    clock.advance(minutes=16)
    await tick(w)
    assert await w.alerts() == [] and len(w.repository().snapshots) == 1
    # Its end could not even be recorded: the next tick does it.
    with monkeypatch.context() as patch:
        patch.setattr(archive, "check", broken)
        patch.setattr(w.service, "_record_failure", broken)
        assert (await w.back_up()).status == "running"
    assert "was not recorded" in caplog.text
    assert PORTAINER_ENV_SECRET not in caplog.text, "an error's message is in the log"
    await tick(w)
    [last] = [o for o in await w.rows(Operation) if o.failure_reason][-1:]
    assert last.failure_reason == "backup_failed" and len(await w.alerts()) == 1


async def test_an_unexpected_error_leaves_the_copies_already_written(
    make: MakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One destination has its copy when the run breaks: only the other one failed."""
    w = await make(destinations=2)
    await tick(w)
    write, done = w.service._write, []

    async def second_breaks(*args: Any) -> Any:
        if done:
            raise RuntimeError("invented")
        done.append(await write(*args))
        return done[0]

    with monkeypatch.context() as patch:
        patch.setattr(w.service, "_write", second_breaks)
        op = await w.back_up()
    assert op.status == "failed"
    states = {r.destination_id: r.status for r in await w.rows(PortainerBackup)}
    assert states.pop(done[0].destination_id) == "ok"
    assert list(states.values()) == ["failed"]


async def test_a_broken_tick_logs_the_kind_of_error_only(
    make: MakeWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    w = await make()
    logged = asyncio.Event()

    async def broken(*_args: Any) -> None:
        logged.set()
        raise RuntimeError("invented " + PORTAINER_ENV_SECRET)

    monkeypatch.setattr(w.service, "tick", broken)
    loop = asyncio.create_task(w.service.run())
    await asyncio.wait_for(logged.wait(), 5)
    await asyncio.sleep(0)
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    assert "schedule failed" in caplog.text
    assert PORTAINER_ENV_SECRET not in caplog.text, "an error's message is in the log"


async def test_two_backups_of_an_instance_are_spaced(make: MakeWorld) -> None:
    w = await make(limits=pb.Limits(gap=timedelta(seconds=0.2), again=timedelta(0)))
    w.fake.backup.backup_modes = ["no_database"]
    loop = asyncio.get_running_loop()
    before = loop.time()
    await w.back_up()
    assert w.fake.backup.backups == 2 and loop.time() - before >= 0.2


async def test_a_central_that_stops_lets_go_of_a_backup_inside_portainer(make: MakeWorld) -> None:
    w = await make()
    w.fake.backup.backup_gate = asyncio.Event()
    op_id = await w.service.request(w.instance_id, PortainerBackupTrigger.MANUAL)
    await w.service.tick()
    while not w.fake.backup.backup_running:
        await asyncio.sleep(0)
    await asyncio.wait_for(w.service.close(), 5)
    assert spooled(w) == []
    assert (await w.operation(op_id)).status == "running"
    again = pb.PortainerBackups(w.runtime)
    assert await again.recover() == 1
    op = await w.operation(op_id)
    assert (op.status, op.failure_reason) == ("failed", "interrupted")


async def test_settings_and_copies_are_in_the_catalog(make: MakeWorld) -> None:
    w = await make()
    await tick(w)
    await w.back_up()
    encoded = catalog_format.encode(await catalog_format.read_catalog(w.runtime.engine))
    catalog = catalog_format.decode(encoded)
    settings = catalog.table("portainer_backup_settings")
    copies = catalog.table("portainer_backups")
    assert settings is not None and copies is not None
    assert [len(settings.rows), len(copies.rows)] == [1, 1]
    [copy] = await w.copies()
    assert copy.snapshot_id in copies.rows[0] and copy.sha256 in copies.rows[0]
    assert w.runtime.keys is not None
    password = w.runtime.keys.portainer_backup_password(w.instance_id)
    assert password.encode() not in encoded


# --- asking for a run -----------------------------------------------------------------------------


async def test_a_run_is_refused_with_its_reason(make: MakeWorld) -> None:
    w = await make()
    manual = PortainerBackupTrigger.MANUAL
    with pytest.raises(PortainerError) as err:
        await w.service.request(uuid4(), manual)
    assert err.value.code == "not_found"
    await w.service.request(w.instance_id, manual)
    with pytest.raises(PortainerError) as err:
        await w.service.request(w.instance_id, manual)
    assert err.value.code == "backup_running"
    await w.service.tick()
    await w.service.idle()
    async with w.sessions() as db:
        await settings_store.set_value(db, hold.HOLD, hold_value())
        await db.commit()
    with pytest.raises(PortainerError) as err:
        await w.service.request(w.instance_id, manual)
    assert err.value.code == "recovery_hold"


def hold_value() -> Any:
    return {"since": "2026-12-01T00:00:00+00:00", "cutoff": "2026-12-01T00:00:00+00:00"}


async def test_without_destinations_nothing_is_asked_of_portainer(make: MakeWorld) -> None:
    w = await make(destinations=0)
    with pytest.raises(PortainerError) as err:
        await w.service.request(w.instance_id, PortainerBackupTrigger.MANUAL)
    assert err.value.code == "no_destination" and w.fake.backup.backups == 0


# --- schedule -------------------------------------------------------------------------------------


async def settings_of(w: World) -> PortainerBackupSettings:
    async with w.sessions() as db:
        row = await db.get(PortainerBackupSettings, w.instance_id)
        assert row is not None
        return row


async def tick(w: World) -> None:
    await w.service.tick()
    await w.service.idle()


async def test_every_instance_gets_the_defaults(make: MakeWorld, clock: Clock) -> None:
    w = await make()
    async with w.sessions() as db:
        await settings_store.set_value(
            db, RETENTION_DEFAULT, PolicyCounts(keep_last=0, daily=3, weekly=2, monthly=1)
        )
        await db.commit()
    await tick(w)
    row = await settings_of(w)
    assert (row.enabled, row.at, row.weekdays) == (True, "04:00", list(range(7)))
    assert row.keep == {"keep_last": 0, "daily": 3, "weekly": 2, "monthly": 1, "yearly": 0}
    assert row.next_run_at is not None and timedelta(0) < row.next_run_at - clock.now <= timedelta(
        days=1
    )
    # The instance is new: no due time was missed, so nothing runs before the first one.
    assert w.fake.backup.backups == 0


async def test_a_run_at_its_time_and_then_at_the_next_one(make: MakeWorld, clock: Clock) -> None:
    w = await make()
    await tick(w)
    due = (await settings_of(w)).next_run_at
    assert due is not None
    clock.now = due - timedelta(seconds=1)
    await tick(w)
    assert w.fake.backup.backups == 0
    clock.now = due + timedelta(seconds=1)
    await tick(w)
    await tick(w)
    assert [c.trigger for c in await w.copies()] == ["schedule"]
    assert (await settings_of(w)).next_run_at == due + timedelta(days=1)
    clock.now = due + timedelta(days=1, seconds=1)
    await tick(w)
    assert len(await w.copies()) == 2


async def test_switched_off_nothing_runs_and_its_alerts_close(
    make: MakeWorld, clock: Clock
) -> None:
    w = await make()
    await tick(w)
    w.fake.backup.backup_modes = ["401"]
    await w.back_up()
    assert len(await w.alerts()) == 1
    async with w.sessions() as db:
        row = await db.get(PortainerBackupSettings, w.instance_id)
        assert row is not None
        await pb.change_settings(
            db, row, enabled=False, at="04:00", weekdays=[0], keep=PolicyCounts(daily=1)
        )
        await db.commit()
    before = w.fake.backup.backups
    clock.advance(days=9)
    await tick(w)
    assert await w.alerts() == [] and w.fake.backup.backups == before
    # By hand it still works; a failure then has no lasting alert to leave open.
    assert (await w.back_up()).status == "succeeded"


async def test_a_run_missed_while_off_is_made_up_for_at_start(
    make: MakeWorld, clock: Clock
) -> None:
    w = await make(destinations=2)
    await tick(w)
    clock.advance(days=1)
    await tick(w)
    assert len(await w.copies()) == 2
    clock.advance(days=2)
    w.repository(1).failure = None
    again = pb.PortainerBackups(w.runtime, limits=w.service.limits)
    again.restic = w.service.restic  # type: ignore[method-assign]
    await again.tick()
    await again.idle()
    assert [c.trigger for c in await w.copies()] == ["schedule"] * 2 + ["late"] * 2
    # Once: a start right after finds its copies.
    third = pb.PortainerBackups(w.runtime, limits=w.service.limits)
    await third.tick()
    await third.idle()
    assert len(await w.copies()) == 4


async def test_a_failed_destination_is_tried_again_alone(make: MakeWorld, clock: Clock) -> None:
    w = await make(destinations=2)
    await tick(w)
    w.repository(1).failure = ResticError("connection refused", exit_code=1)
    clock.advance(days=1)
    await tick(w)
    assert w.fake.backup.backups == 1
    clock.advance(minutes=14)
    await tick(w)
    assert w.fake.backup.backups == 1
    clock.advance(minutes=2)
    await tick(w)
    assert w.fake.backup.backups == 2  # 15 minutes: the archive is asked for again
    clock.advance(minutes=30)
    await tick(w)
    assert w.fake.backup.backups == 2  # then every hour
    w.repository(1).failure = None
    clock.advance(minutes=31)
    await tick(w)
    assert w.fake.backup.backups == 3 and await w.alerts() == []
    ok = [c.destination_id for c in await w.copies() if c.status == "ok"]
    assert sorted(ok) == sorted(w.destinations)  # the good destination got nothing twice
    clock.advance(hours=2)
    await tick(w)
    assert w.fake.backup.backups == 3


async def test_held_after_a_recovery_nothing_starts(make: MakeWorld, clock: Clock) -> None:
    w = await make()
    await tick(w)
    async with w.sessions() as db:
        await settings_store.set_value(db, hold.HOLD, hold_value())
        await db.commit()
    clock.advance(days=3)
    await tick(w)
    assert w.fake.backup.backups == 0 and await w.rows(Operation) == []


async def test_a_deleted_instance_leaves_its_copies_and_no_alert(make: MakeWorld) -> None:
    w = await make()
    await tick(w)
    await w.back_up()
    w.fake.backup.backup_modes = ["401"]
    await w.back_up()
    assert len(await w.alerts()) == 1
    async with w.sessions() as db:
        await db.delete(await db.get(PortainerInstance, w.instance_id))
        await db.commit()
    await tick(w)
    assert await w.alerts() == []
    assert {c.status for c in await w.copies()} == {"ok", "failed"}
    async with w.sessions() as db:
        assert await db.get(PortainerBackupSettings, w.instance_id) is None


# --- retention ------------------------------------------------------------------------------------


async def test_old_copies_go_by_their_ids_and_the_newest_good_one_stays(
    make: MakeWorld, clock: Clock
) -> None:
    w = await make()
    await tick(w)
    async with w.sessions() as db:
        row = await db.get(PortainerBackupSettings, w.instance_id)
        assert row is not None
        row.keep = {"keep_last": 0, "daily": 2, "weekly": 0, "monthly": 0}
        await db.commit()
    for _ in range(4):
        await w.back_up()
        clock.advance(days=1)
    copies = await w.copies()
    assert [c.status for c in copies] == ["forgotten", "forgotten", "ok", "ok"]
    assert set(w.repository().snapshots) == {c.snapshot_id for c in copies[2:]}
    assert w.repository().pruned == 2
    # Unchecked copies never push the last good one out.
    w.fake.backup.backup_modes = ["fips"] * 4
    for _ in range(4):
        await w.back_up()
        clock.advance(days=1)
    assert copies[3].id in {c.id for c in await w.copies() if c.status == "ok"}


async def test_a_snapshot_already_gone_does_not_stop_the_clean_up(
    make: MakeWorld, clock: Clock
) -> None:
    w = await make()
    await tick(w)
    async with w.sessions() as db:
        row = await db.get(PortainerBackupSettings, w.instance_id)
        assert row is not None
        row.keep = {"keep_last": 1, "daily": 0, "weekly": 0, "monthly": 0}
        await db.commit()
    await w.back_up()
    w.repository().snapshots.clear()
    clock.advance(minutes=1)
    assert (await w.back_up()).status == "succeeded"
    assert [c.status for c in await w.copies()] == ["forgotten", "ok"]


async def test_history_is_purged(make: MakeWorld, clock: Clock) -> None:
    w = await make()
    w.fake.backup.backup_modes = ["401"]
    await w.back_up()
    async with w.sessions() as db:
        db.add(
            PortainerBackup(
                instance_id=w.instance_id,
                instance_name="portainer-example",
                destination_id=w.destinations[0],
                run_id=uuid4(),
                trigger="manual",
                status="forgotten",
                forgotten_at=clock.now,
            )
        )
        await db.commit()
    clock.advance(days=181)
    async with w.sessions() as db:
        row = await db.get(PortainerBackupSettings, w.instance_id)
        assert row is not None
        row.enabled = False
        await db.commit()
    await tick(w)
    assert await w.rows(Operation) == []
    assert [c.status for c in await w.copies()] == ["failed"]


# --- migrations and restores ----------------------------------------------------------------------


async def a_stretch(w: World, status: str) -> UUID:
    """A migration step of a stack whose Portainer is the instance."""
    async with w.sessions() as db:
        nodes = [Node(name=n, portainer_instance_id=w.instance_id) for n in ("one", "two")]
        db.add_all(nodes)
        await db.flush()
        stack = Stack(node_id=nodes[0].id, key="compose:example", kind="compose", name="example")
        db.add(stack)
        await db.flush()
        mig = StackMigration(
            stack_id=stack.id,
            origin_node_id=nodes[0].id,
            target_node_id=nodes[1].id,
            created_by="admin-example",
        )
        db.add(mig)
        await db.flush()
        op = Operation(
            type="migration.switch",
            status=status,
            requested_by="system",
            migration_id=mig.id,
            deadline_at=utcnow(),
        )
        db.add(op)
        await db.commit()
        return op.id


async def test_a_backup_is_put_off_while_a_migration_step_runs(make: MakeWorld) -> None:
    w = await make()
    stretch = await a_stretch(w, "running")
    op_id = await w.service.request(w.instance_id, PortainerBackupTrigger.MANUAL)
    await tick(w)
    assert (await w.operation(op_id)).status == "pending" and w.fake.backup.backups == 0
    async with w.sessions() as db:
        [mig] = await db.scalars(select(StackMigration))
        assert await pb.instances_of(db, mig) == {w.instance_id}
    await asyncio.wait_for(w.service.let_finish(mig), 1)  # nothing to wait for
    async with w.sessions() as db:
        op = await db.get(Operation, stretch)
        assert op is not None
        op.status = "succeeded"
        await db.commit()
    await tick(w)
    assert (await w.operation(op_id)).status == "succeeded" and w.fake.backup.backups == 1


async def test_a_step_that_finds_a_backup_waits_for_portainer_not_for_the_destination(
    make: MakeWorld,
) -> None:
    w = await make()
    gate = w.fake.backup.backup_gate = asyncio.Event()
    running = asyncio.create_task(w.back_up())
    while not w.fake.backup.backup_running:
        await asyncio.sleep(0)
    await a_stretch(w, "running")
    async with w.sessions() as db:
        [mig] = await db.scalars(select(StackMigration))
    waiting = asyncio.create_task(w.service.let_finish(mig))
    await asyncio.sleep(0.02)
    assert not waiting.done()
    gate.set()
    await asyncio.wait_for(waiting, 5)
    assert (await running).status == "succeeded"


# --- the weekly check -----------------------------------------------------------------------------


@needs_restic
async def test_a_maintenance_pass_checks_the_repository(
    make: MakeWorld,
    tmp_path: Path,
    restic_on_path: str,  # noqa: F811
) -> None:
    w = await make(restic_binary=RESTIC)
    await w.back_up()
    w.runtime.maintenance_alerts = AlertMaintenanceHooks()
    maintenance = MaintenanceService(w.runtime)

    async def check() -> RepositoryCheckState:
        await maintenance.start()
        await maintenance.run_now("system")
        async with asyncio.timeout(60):
            while True:
                await maintenance.tick()
                async with w.sessions() as db:
                    [last, *_] = await db.scalars(
                        select(MaintenancePass).order_by(MaintenancePass.id.desc())
                    )
                    if last.finished_at is not None:
                        assert last.total == 1
                        [state] = await db.scalars(select(RepositoryCheckState))
                        return state
                await asyncio.sleep(0.05)

    try:
        state = await check()
        assert state.target == f"portainer:{w.instance_id.hex}:{w.destinations[0].hex}"
        assert state.last_check_outcome == "passed"
        # A damaged file, once the instance is gone: its copies are still checked.
        async with w.sessions() as db:
            await db.delete(await db.get(PortainerInstance, w.instance_id))
            await db.commit()
        folder = tmp_path / "destination-0/ferryway/portainer" / str(w.instance_id)
        for pack in (folder / "data").glob("*/*"):
            pack.unlink()
        state = await check()
        assert state.last_check_outcome == "errors"
        [alert] = await w.rows(Alert)
        assert (alert.event, alert.params["variant"], alert.params["portainer"]) == (
            "integrity_check_failed",
            "portainer",
            "portainer-example",
        )
        message = build_message(
            alert, language="en", resolved=False, web_url=None, zone=ZoneInfo("UTC")
        )
        assert message.title == (
            "Integrity check failed for the configuration backups of Portainer "
            "portainer-example on destination nas-0"
        )
    finally:
        await maintenance.close()
