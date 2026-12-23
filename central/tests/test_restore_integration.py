"""Stage 10 wired to the other stages: the restore alerts on stage 7, the copies a started
restore uses kept by stage 9, and the one repository lock shared with stage 9 maintenance."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.backup import locks as backup_locks
from ferryway_central.db.models import Operation
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_destinations import Repository
from ferryway_central.db.models_operations import LockMode, LockResource
from ferryway_central.db.models_restore import Restore, StackKeyClaim
from ferryway_central.maintenance import locks as maintenance_locks
from ferryway_central.migration.alerting import NOT_RESTARTED_REASONS, MigrationRef
from ferryway_central.notify import catalog, service
from ferryway_central.notify.events import EventId
from ferryway_central.notify.migration_hooks import AlertMigrationHooks
from ferryway_central.notify.restore_hooks import AlertRestoreHooks
from ferryway_central.notify.worker import Notifier
from ferryway_central.restores.alerting import StackRef
from ferryway_central.restores.service import OpenRestoreCopies
from tests.maintenance_fixtures import FakeAccess, World, make_world
from tests.test_maintenance_forget import T0, copies, daily_copies, run_forget

ZONE = ZoneInfo("UTC")


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> World:
    return await make_world(session_factory, FakeAccess(tmp_path))


async def _operation(world: World, type_: str, status: str) -> UUID:
    async with world.sessions() as db:
        op = Operation(
            type=type_,
            node_id=world.node_id,
            stack_id=world.stack_id,
            status=status,
            requested_by="system",
            deadline_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        db.add(op)
        await db.commit()
        return op.id


async def _restore(world: World, copy_id: UUID, operation_id: UUID | None) -> UUID:
    async with world.sessions() as db:
        r = Restore(
            state="started" if operation_id else "ready",
            mode="in_place",
            stack_id=world.stack_id,
            copy_id=copy_id,
            repository_id=world.repository_id,
            data_snapshot_id="d" * 64,
            target_node_id=world.node_id,
            source_node_id=world.node_id,
            operation_id=operation_id,
            created_by="system",
            expires_at=datetime(2026, 12, 31, tzinfo=UTC),
        )
        db.add(r)
        await db.commit()
        return r.id


async def _alerts(world: World, event: EventId) -> list[Alert]:
    async with world.sessions() as db:
        return list(
            await db.scalars(select(Alert).where(Alert.event == event.value).order_by(Alert.id))
        )


def _ref(world: World, operation_id: UUID | None = None) -> StackRef:
    return StackRef(
        stack_id=world.stack_id,
        stack_name="example",
        node_id=world.node_id,
        node_name="node-example",
        restore_id=uuid4(),
        operation_id=operation_id,
    )


# --- stage 7: the restore alerts ------------------------------------------------------------


async def test_stack_not_restarted_after_a_restore_names_the_reason(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    parent = await _operation(world, "restore", "running")
    await hooks.stack_not_restarted(
        _ref(world, parent), ["app-example-1: exited/unhealthy", "db-1: running/-"], "not_healthy"
    )
    [alert] = await _alerts(world, EventId.STACK_NOT_RESTARTED)
    assert alert.status == "open" and alert.severity == "critical"
    assert alert.key == f"stack:{world.stack_id}"
    assert alert.node_id == world.node_id and alert.operation_id == parent
    assert alert.params["variant"] == "restore" and alert.params["reason"] == "not_healthy"
    assert alert.params["container"] == "app-example-1"
    assert alert.params["container_state"] == "exited"
    msg = service.build_message(
        alert, language="en", resolved=False, web_url="https://ferryway.example.test", zone=ZONE
    )
    assert msg.title == "Stack example on node-example is not running after a restore"
    assert "not every container became healthy" in msg.text
    assert f"/activity/{parent}" in msg.text
    it = service.build_message(alert, language="it", resolved=False, web_url=None, zone=ZONE)
    assert it.title == "Lo stack example su node-example non è in esecuzione dopo un ripristino"

    # A later healthy start closes it, with the event's usual "running again".
    await hooks.stack_restarted(_ref(world))
    [closed] = await _alerts(world, EventId.STACK_NOT_RESTARTED)
    assert closed.status == "closed"
    done = service.build_message(closed, language="en", resolved=True, web_url=None, zone=ZONE)
    assert done.title == "Stack example on node-example is running again"


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        ("rollback_blocked", "neither node can be reached"),
        ("stop_outcome_unknown", "Start the stack as it is"),
        ("start_anyway_not_healthy", "started as it is"),
        ("origin_not_healthy", "original node"),
        ("<b>odd</b>", "Failure code: other"),
    ],
)
async def test_every_restore_reason_is_explained(world: World, reason: str, text: str) -> None:
    await AlertRestoreHooks(world.sessions).stack_not_restarted(_ref(world), [], reason)
    [alert] = await _alerts(world, EventId.STACK_NOT_RESTARTED)
    assert alert.params["container"] is None and alert.params["container_state"] is None
    msg = service.build_message(alert, language="en", resolved=False, web_url=None, zone=ZONE)
    assert text in msg.text


async def test_stack_running_on_the_node_it_left_is_a_one_shot_high_alert(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    stop = await _operation(world, "stack.stop", "pending")
    for _ in range(2):
        await hooks.stack_running_on_left_node(_ref(world, stop))
    alerts = await _alerts(world, EventId.STACK_RUNNING_ON_LEFT_NODE)
    assert len(alerts) == 2  # one-shot: never deduplicated
    assert {a.status for a in alerts} == {"closed"} and {a.severity for a in alerts} == {"high"}
    assert alerts[0].node_id == world.node_id and alerts[0].operation_id == stop
    msg = service.build_message(alerts[0], language="en", resolved=False, web_url=None, zone=ZONE)
    assert "found running on node node-example" in msg.title


async def _claim(world: World, state: str) -> UUID:
    async with world.sessions() as db:
        claim = StackKeyClaim(
            node_id=world.node_id,
            key="compose:example",
            stack_id=world.stack_id,
            kind="remnant",
            detail={"containers": [{"name": "app-1", "state": state, "restart_policy": "no"}]},
        )
        db.add(claim)
        await db.commit()
        return claim.id


async def _set_claim(world: World, claim_id: UUID, **values: Any) -> None:
    async with world.sessions() as db:
        claim = await db.get(StackKeyClaim, claim_id)
        assert claim is not None
        for name, value in values.items():
            setattr(claim, name, value)
        await db.commit()


async def test_stack_on_two_nodes_is_a_lasting_critical_alert(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    worker = Notifier(world.sessions, lambda: None)
    await _claim(world, "running")
    stop = await _operation(world, "stack.stop", "failed")
    for _ in range(2):
        await hooks.stack_running_on_two_nodes(_ref(world, stop))
    [alert] = await _alerts(world, EventId.STACK_RUNNING_ON_TWO_NODES)
    assert (alert.status, alert.severity, alert.occurrences) == ("open", "critical", 2)
    assert alert.node_id == world.node_id and alert.operation_id == stop
    en, it = (
        service.build_message(alert, language=lang, resolved=False, web_url=None, zone=ZONE).title
        for lang in ("en", "it")
    )
    assert "Stack example may be running on two nodes" in en and "Stop it by hand" in en
    assert "Lo stack example potrebbe essere in esecuzione su due nodi" in it
    # It still runs there: the worker keeps the alert. A stop that succeeds closes it.
    await worker.check_two_nodes()
    [alert] = await _alerts(world, EventId.STACK_RUNNING_ON_TWO_NODES)
    assert alert.status == "open"
    await hooks.stack_stopped_on_left_node(_ref(world))
    [alert] = await _alerts(world, EventId.STACK_RUNNING_ON_TWO_NODES)
    assert (alert.status, alert.closed_by) == ("closed", "system")


@pytest.mark.parametrize(
    ("change", "closed_by"),
    [
        # Stopped by hand: the next inventory shows nothing running.
        ({"detail": {"containers": [{"state": "exited", "restart_policy": "no"}]}}, "system"),
        # Removed by hand.
        ({"closed_at": T0, "closed_reason": "gone"}, "system"),
        # "Forget": it may run still, but it is no longer watched.
        ({"closed_at": T0, "closed_reason": "forgotten"}, "gone"),
        # Stopped, but Docker would start it at the next boot of the node.
        ({"detail": {"containers": [{"state": "exited", "restart_policy": "always"}]}}, None),
    ],
)
async def test_two_nodes_alert_follows_the_node(
    world: World, change: dict[str, Any], closed_by: str | None
) -> None:
    claim = await _claim(world, "running")
    await AlertRestoreHooks(world.sessions).stack_running_on_two_nodes(_ref(world))
    await _set_claim(world, claim, **change)
    await Notifier(world.sessions, lambda: None).check_two_nodes()
    [alert] = await _alerts(world, EventId.STACK_RUNNING_ON_TWO_NODES)
    assert alert.closed_by == closed_by
    assert alert.status == ("closed" if closed_by else "open")


async def test_partial_in_place_write_is_a_lasting_high_alert(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    await hooks.restore_data_failed(_ref(world), ["example_db"], state="running")
    await hooks.restore_data_failed(_ref(world), ["example_app"], state="running")
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.status == "open" and alert.severity == "high"
    # A second failed run adds its targets to those of the open alert.
    assert alert.params["targets"] == ["example_app", "example_db"]
    assert alert.params["targets_unknown"] is False
    msg = service.build_message(alert, language="en", resolved=False, web_url=None, zone=ZONE)
    assert "failed partway through the write" in msg.title and "runs again" in msg.title
    # A later restore of only some of the targets leaves it open.
    await hooks.restore_data_complete(_ref(world), ["example_db"], every_item=False)
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.status == "open"
    await hooks.restore_data_complete(
        _ref(world), ["example_app", "example_db", "/srv/example"], every_item=True
    )
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.status == "closed"


async def test_partial_write_on_a_stopped_stack_says_it_stays_stopped(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    await hooks.restore_data_failed(_ref(world), ["example_db"], state="stopped")
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    msg = service.build_message(alert, language="en", resolved=False, web_url=None, zone=ZONE)
    assert "stays stopped" in msg.title
    # Started again but not healthy: its own text.
    await hooks.restore_data_failed(_ref(world), ["example_db"], state="unhealthy")
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    for language in ("en", "it"):
        msg = service.build_message(
            alert, language=language, resolved=False, web_url=None, zone=ZONE
        )
        assert "{" not in msg.title
    msg = service.build_message(alert, language="en", resolved=False, web_url=None, zone=ZONE)
    assert "not healthy" in msg.title
    # A later failed run that started the stack replaces the variant.
    await hooks.restore_data_failed(_ref(world), ["example_db"], state="running")
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    msg = service.build_message(alert, language="en", resolved=False, web_url=None, zone=ZONE)
    assert "runs again" in msg.title


async def test_partial_write_with_too_many_targets_needs_every_item(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    many = [f"example_{i:03}" for i in range(service.MAX_LIST + 1)]
    await hooks.restore_data_failed(_ref(world), many, state="running")
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.params["targets_unknown"] is True and alert.params["targets"] == []
    await hooks.restore_data_complete(_ref(world), many, every_item=False)
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.status == "open", "the targets are not all known: a subset never closes it"
    await hooks.restore_data_complete(_ref(world), many, every_item=True)
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.status == "closed"


async def test_full_stack_restore_closes_a_partial_write(world: World) -> None:
    hooks = AlertRestoreHooks(world.sessions)
    await hooks.restore_data_failed(_ref(world), ["example_db"], state="running")
    await hooks.restore_data_complete(_ref(world), None, every_item=False)
    [alert] = await _alerts(world, EventId.RESTORE_DATA_FAILED)
    assert alert.status == "closed"


async def test_operation_unknown_is_left_to_the_alert_worker(world: World) -> None:
    await AlertRestoreHooks(world.sessions).operation_unknown(_ref(world), T0)
    assert await _alerts(world, EventId.OPERATION_UNKNOWN) == []


async def test_a_failed_alert_write_never_breaks_the_restore(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> AsyncSession:
        raise RuntimeError("database gone")

    hooks = AlertRestoreHooks(world.sessions)
    hooks._session_factory = type("Broken", (), {"begin": staticmethod(broken)})()  # type: ignore[assignment]
    with caplog.at_level(logging.ERROR):
        await hooks.stack_not_restarted(_ref(world), [], "not_healthy")
    assert "could not record the stack not restarted alert (RuntimeError)" in caplog.text


async def test_removed_stack_gets_no_alert(world: World) -> None:
    ref = StackRef(uuid4(), "gone", world.node_id, "node-example")
    await AlertRestoreHooks(world.sessions).stack_not_restarted(ref, [], "not_healthy")
    assert await _alerts(world, EventId.STACK_NOT_RESTARTED) == []


# --- stage 9: copies in use and the repository lock -----------------------------------------


async def test_retention_never_forgets_the_copy_of_a_started_restore(world: World) -> None:
    world.runtime.copies_in_use = OpenRestoreCopies()
    ids = await daily_copies(world, 3)
    # A draft protects nothing; a started restore does until its parent is final.
    await _restore(world, ids[0], None)
    parent = await _operation(world, "restore", "running")
    await _restore(world, ids[1], parent)
    result = await run_forget(world, T0 + timedelta(days=4), only={ids[1]})
    assert (result.outcome, result.reason) == ("refused", "copy_in_use")
    async with world.sessions() as db:
        assert await OpenRestoreCopies().open_copies(db, world.repository_id) == {ids[1]}
    result = await run_forget(world, T0 + timedelta(days=4), only={ids[0]})
    assert result.outcome == "done"
    async with world.sessions() as db:
        op = await db.get(Operation, parent)
        assert op is not None
        op.status = "succeeded"
        await db.commit()
    result = await run_forget(world, T0 + timedelta(days=4), only={ids[1]})
    assert result.outcome == "done"
    assert (await copies(world))[ids[1]].status == "forgotten"


async def test_restore_waits_while_maintenance_holds_the_repository(world: World) -> None:
    maintenance_op = await _operation(world, "prune", "pending")
    restore_op = await _operation(world, "restore", "running")
    wanted = [(LockResource.REPOSITORY, world.repository_id, LockMode.SHARED)]
    held = maintenance_locks.hold(world.runtime, world.repository_id, maintenance_op)  # type: ignore[arg-type]
    async with held, world.sessions() as db:
        assert not await backup_locks.try_acquire(db, restore_op, wanted)
        await db.rollback()
    async with world.sessions() as db:
        assert await backup_locks.try_acquire(db, restore_op, wanted)
        await db.commit()
    with pytest.raises(maintenance_locks.BusyError):
        async with maintenance_locks.hold(world.runtime, world.repository_id, maintenance_op):  # type: ignore[arg-type]
            pass


async def test_repository_lock_waits_for_the_repository_row(world: World) -> None:
    """PostgreSQL: a shared repository lock is taken under the repository row lock that the
    maintenance lock takes before its exclusive row, so the two are never inserted side by
    side. (SQLite serialises writers.)"""
    if world.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL only")
    restore_op = await _operation(world, "restore", "running")
    wanted = [(LockResource.REPOSITORY, world.repository_id, LockMode.SHARED)]
    async with world.sessions() as holder:
        await holder.execute(
            select(Repository.id).where(Repository.id == world.repository_id).with_for_update()
        )

        async def take() -> bool:
            async with world.sessions() as db:
                taken = await backup_locks.try_acquire(db, restore_op, wanted)
                await db.commit()
                return taken

        task = asyncio.create_task(take())
        await asyncio.sleep(0.3)
        assert not task.done()  # waits for the row
        await holder.rollback()
    assert await asyncio.wait_for(task, 10)


async def test_check_send_leaves_the_repository_row_free(world: World) -> None:
    """PostgreSQL: a preflight check takes its shared row without the repository row lock,
    because it then waits for the stage 5 guard in the same transaction, and maintenance takes
    that guard before the row (holding both in opposite orders would hang both)."""
    if world.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL only")
    check_op = await _operation(world, "restore.data.check", "pending")
    wanted = [(LockResource.REPOSITORY, world.repository_id, LockMode.SHARED)]
    async with world.sessions() as db:
        assert await backup_locks.try_acquire(db, check_op, wanted, lock_rows=False)
        async with world.sessions() as other:
            row = await asyncio.wait_for(
                other.scalar(
                    select(Repository.id)
                    .where(Repository.id == world.repository_id)
                    .with_for_update(nowait=True)
                ),
                10,
            )
            assert row == world.repository_id
            await other.rollback()
        await db.rollback()


# --- the migration's own reasons (phase 2) --------------------------------------------------


@pytest.mark.parametrize("language", ["en", "it"])
async def test_every_migration_reason_has_its_own_text(world: World, language: str) -> None:
    """Variant ``migration``: never the restore's explanations, which name its page."""
    ref = MigrationRef(
        migration_id=uuid4(),
        stack_id=world.stack_id,
        stack_name="example",
        node_id=world.node_id,
        node_name="node-example",
        from_node="node-example-a",
        to_node="node-example-b",
    )
    hooks = AlertMigrationHooks(world.sessions)
    reasons = catalog._catalogs()[language]["reasons"]
    assert set(reasons["migration"]) == NOT_RESTARTED_REASONS
    for reason in sorted(NOT_RESTARTED_REASONS):
        await hooks.stack_not_restarted(ref, [], reason)
        found = await _alerts(world, EventId.STACK_NOT_RESTARTED)
        [alert] = [a for a in found if a.status == "open"]
        assert alert.params["reason"] == reason
        msg = service.build_message(
            alert, language=language, resolved=False, web_url=None, zone=ZONE
        )
        assert reasons["migration"][reason].format(node="node-example") in msg.text
        assert reasons["restore"].get(reason) not in msg.text.splitlines()
        await hooks.stack_restarted(ref)


async def test_every_migration_alert_leads_to_its_migration(world: World) -> None:
    """F47: the page the user needs, and the two nodes by name."""
    ref = MigrationRef(
        migration_id=uuid4(),
        stack_id=world.stack_id,
        stack_name="example",
        node_id=world.node_id,
        node_name="node-example-a",
        from_node="node-example-a",
        to_node="node-example-b",
    )
    hooks = AlertMigrationHooks(world.sessions)
    await hooks.stack_not_restarted(ref, [], "rollback_blocked")
    await hooks.rolled_back(ref, "not_healthy")
    await hooks.waiting(ref)
    for event in (
        EventId.STACK_NOT_RESTARTED,
        EventId.MIGRATION_ROLLED_BACK,
        EventId.MIGRATION_WAITING,
    ):
        [alert] = await _alerts(world, event)
        assert alert.params["migration_id"] == str(ref.migration_id), event
        nodes = (alert.params["from_node"], alert.params["to_node"])
        assert nodes == ("node-example-a", "node-example-b"), event
        msg = service.build_message(
            alert, language="en", resolved=False, web_url="https://central.example.test", zone=ZONE
        )
        assert f"https://central.example.test/migrations/{ref.migration_id}" in msg.text, event
        if event is EventId.MIGRATION_WAITING:
            assert "node-example-a" in msg.title and "node-example-b" in msg.title
