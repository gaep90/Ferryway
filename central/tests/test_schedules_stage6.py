"""Backup rounds (stage 8) against the real stage 6 service: the per-operation queue deadline
(kept when the operation goes back to the queue), the re-check before sending
(``_round_active`` -> ``dispatch_allowed``) and the wake-up of the scheduler."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock
from ferryway_central.backup.service import BackupService
from ferryway_central.db.models import Operation
from ferryway_central.db.models_operations import CopyKind
from tests.schedules_fixtures import Env, utc

NOW = utc(2027, 1, 12, 9, 0)


class Waker:
    def __init__(self) -> None:
        self.calls = 0

    def wake(self) -> None:
        self.calls += 1


@pytest.fixture
async def env(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Env]:
    e = Env(session_factory, NOW)
    previous = clock.set_source(lambda: e.now)
    try:
        yield e
    finally:
        await e.svc.close()
        clock.set_source(previous)


async def test_queue_deadline_kept_through_a_requeue(env: Env) -> None:
    node = await env.node()
    stack = await env.stack(node, "app-example")
    service = BackupService(env.rt)  # type: ignore[arg-type]
    try:
        op_id, _ = await service.request(
            stack, "system", kind=CopyKind.SCHEDULED, queue_deadline=timedelta(minutes=60)
        )
        async with env.sessions() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            assert op.deadline_at == NOW + timedelta(minutes=60)
            assert op.params == {"queue_deadline": (NOW + timedelta(minutes=60)).isoformat()}
            # Sent, then back to the queue (never journaled): the round's deadline holds.
            op.status, op.sent_at, op.deadline_at = "unknown", NOW, NOW + timedelta(minutes=5)
            await service._requeue(db, op, NOW + timedelta(minutes=10), "resent")
            assert op.deadline_at == NOW + timedelta(minutes=60)
            await db.commit()
        manual, _ = await service.request(await env.stack(node, "other-example"), "system")
        async with env.sessions() as db:
            op = await db.get(Operation, manual)
            assert op is not None and op.deadline_at == NOW + timedelta(hours=12)
    finally:
        await service.close()


async def test_round_operation_without_owner_is_skipped_round_inactive(env: Env) -> None:
    node = await env.node()
    stack = await env.stack(node, "app-example")
    rid = await env.round([stack])
    service = BackupService(env.rt)  # type: ignore[arg-type]
    try:
        op_id, _ = await service.request(stack, "system", schedule_id=rid)
        assert await service._start(op_id) is True
        async with env.sessions() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            assert (op.status, op.failure_reason) == ("skipped", "round_inactive")
        # A manual backup (no round) passes the same re-check.
        manual, _ = await service.request(stack, "system")
        async with env.sessions() as db:
            op = await db.get(Operation, manual)
            assert op is not None
            assert await service._round_active(db, op) is True
    finally:
        await service.close()


async def test_stage_6_transitions_wake_the_scheduler(env: Env) -> None:
    node = await env.node()
    stack = await env.stack(node, "app-example")
    waker = Waker()
    env.rt.schedules = waker  # type: ignore[assignment]
    service = BackupService(env.rt)  # type: ignore[arg-type]
    try:
        op_id, _ = await service.request(stack, "system")
        assert waker.calls == 1
        await service.cancel(op_id)
        assert waker.calls == 2
    finally:
        await service.close()


class FailedAlerts:
    """Stage 6 ``backup_failed`` hook stand-in (the other hooks are not reached here)."""

    def __init__(self) -> None:
        self.failed: list[str] = []

    async def backup_failed(self, op: object, reason: str, stack_touched: bool) -> None:
        self.failed.append(reason)


async def test_round_inactive_during_preparation_is_skipped_without_alert(env: Env) -> None:
    """The re-check after the inventory read (``_prepare``) finds the round inactive: the
    operation ends ``skipped`` with no "Backup fallito" alert, as the same re-check in
    ``_start`` and ``_send``, and the run item takes the round's reason."""
    from sqlalchemy import delete

    from ferryway_central.db.models_schedules import ScheduleItem

    node = await env.node()
    stack = await env.stack(node, "app-example")
    rid = await env.round([stack])
    run_id = await env.svc.run_now(rid, "admin-example")
    await env.tick()
    (op,) = await env.ops()
    async with env.sessions() as db:
        await db.execute(delete(ScheduleItem).where(ScheduleItem.schedule_id == rid))
        await db.commit()
    alerts = FailedAlerts()
    env.rt.backup_alerts = alerts  # type: ignore[attr-defined]
    service = BackupService(env.rt)  # type: ignore[arg-type]
    try:
        await service._fail_unsent(op.id, "round_inactive", "the round is no longer active")
    finally:
        await service.close()
    async with env.sessions() as db:
        stored = await db.get(Operation, op.id)
        assert stored is not None
        assert (stored.status, stored.failure_reason) == ("skipped", "round_inactive")
    assert alerts.failed == []
    await env.tick(env.advance(seconds=10))
    (item,) = await env.items(run_id)
    assert (item.state, item.reason) == ("skipped", "removed_from_schedule")
    assert env.alerts.of("backup_skipped") == []
    assert (await env.run(run_id)).status == "failed"
    # Any other preparation failure still ends failed with the alert.
    op2, _ = await env.backups.request(stack, "system")
    service = BackupService(env.rt)  # type: ignore[arg-type]
    try:
        await service._fail_unsent(op2, "inventory_failed", "no inventory")
    finally:
        await service.close()
    assert alerts.failed == ["inventory_failed"]


async def test_stale_lock_retry_keeps_the_original_queue_deadline(env: Env) -> None:
    """The retry after a stale lock waits only for the time the original had left (a round's
    60 minutes count from the first request); none is queued once that time is over."""
    from sqlalchemy import select

    node = await env.node()
    stack = await env.stack(node, "app-example")
    alerts = FailedAlerts()
    env.rt.backup_alerts = alerts  # type: ignore[attr-defined]
    service = BackupService(env.rt)  # type: ignore[arg-type]

    async def unlocked(op_id: object) -> Operation | None:
        async with env.sessions() as db:
            return await db.get(Operation, op_id)

    service._unlock = unlocked  # type: ignore[method-assign]
    try:
        first, _ = await service.request(
            stack, "system", kind=CopyKind.SCHEDULED, queue_deadline=timedelta(minutes=60)
        )
        async with env.sessions() as db:
            op = await db.get(Operation, first)
            assert op is not None
            op.status, op.finished_at, op.failure_reason = "failed", NOW, "preflight_locked"
            await db.commit()
        env.advance(minutes=40)
        await service._stale_lock_retry(first)
        async with env.sessions() as db:
            retry = await db.scalar(select(Operation).where(Operation.retry_of == first))
            assert retry is not None
            assert retry.deadline_at == NOW + timedelta(minutes=60)
            retry.status, retry.finished_at = "cancelled", env.now
            await db.commit()
        assert alerts.failed == []
        # The original's time is over: no retry, the failure is alerted.
        second, _ = await service.request(
            stack, "system", kind=CopyKind.SCHEDULED, queue_deadline=timedelta(minutes=5)
        )
        async with env.sessions() as db:
            op = await db.get(Operation, second)
            assert op is not None
            op.status, op.finished_at, op.failure_reason = "failed", env.now, "preflight_locked"
            await db.commit()
        env.advance(minutes=6)
        await service._stale_lock_retry(second)
        async with env.sessions() as db:
            assert await db.scalar(select(Operation).where(Operation.retry_of == second)) is None
        assert alerts.failed == ["preflight_locked"]
    finally:
        await service.close()


async def test_definition_only_copy_succeeds_the_round(env: Env, tmp_path: Path) -> None:
    """Owner decision of 11 Dec: a stack with nothing to copy gets a definition-only copy in
    the round (written by the central, no frame to the node); the item succeeds with a
    complete copy and the run calls the success address."""
    from types import SimpleNamespace

    from ferryway_central.backup.storage import RepositoryRef
    from ferryway_central.db.models_operations import BackupCopy
    from tests.schedules_fixtures import FAILURE_URL, SUCCESS_URL
    from tests.stage6 import DEST_ID, EMPTY, REPO_ID, FakeStorage, RecordingAlerts, add_repository

    node = await env.node()
    stack = await env.stack(node, "app-example")
    rid = await env.round([stack], success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    run_id = await env.svc.run_now(rid, "admin-example")
    await env.tick()
    (op,) = await env.ops()
    rt: Any = env.rt
    rt.backup_storage = FakeStorage(runtime=rt)
    rt.backup_alerts = RecordingAlerts()
    rt.settings = SimpleNamespace(metadata_dir=tmp_path / "ferryway")
    await add_repository(rt, stack, REPO_ID)
    async with env.sessions() as db:
        stored = await db.get(Operation, op.id)
        assert stored is not None
        stored.repository_id = REPO_ID
        await db.commit()
    service = BackupService(rt)
    try:
        plan = {"stack_key": "compose:app-example", "volumes": [], "binds": []}
        await service._definition_only(
            op.id, RepositoryRef(REPO_ID, DEST_ID), {**plan, "definition_only": True}
        )
        await service.idle()
    finally:
        await service.close()
    async with env.sessions() as db:
        stored = await db.get(Operation, op.id)
        assert stored is not None and stored.status == "succeeded"
        copy = await db.scalar(select(BackupCopy).where(BackupCopy.operation_id == op.id))
        assert copy is not None and copy.definition_only and copy.data_snapshot_id == EMPTY
    await env.tick(env.advance(seconds=10))
    (item,) = await env.items(run_id)
    assert (item.state, item.complete) == ("succeeded", True)
    assert (await env.run(run_id)).status == "succeeded"
    assert env.pinger.calls == [(SUCCESS_URL, True)]


async def test_backups_are_refused_while_the_recovery_hold_lasts(env: Env) -> None:
    """Owner decision of 11 Dec (stage 11, Resolved 22): after a restore from the catalog no
    stack is stopped until an administrator confirms that the old central is off; the safety
    copy of a restore (run under the restore's locks) still goes ahead."""
    from ferryway_central.backup.service import BackupRefusedError

    node = await env.node()
    stack = await env.stack(node, "app-example")
    service = BackupService(env.rt)  # type: ignore[arg-type]
    env.rt.recovery_hold.on = True
    try:
        with pytest.raises(BackupRefusedError) as err:
            await service.request(stack, "admin-example")
        assert (err.value.code, err.value.status) == ("recovery_hold", 409)
        async with env.sessions() as db:
            parent = Operation(
                type="restore",
                node_id=node,
                stack_id=stack,
                status="running",
                requested_by="admin-example",
                deadline_at=NOW + timedelta(hours=1),
            )
            db.add(parent)
            await db.commit()
        safety, _ = await service.request(
            stack, "system", kind=CopyKind.PRE_RESTORE, parent_id=parent.id
        )
        assert safety is not None
        env.rt.recovery_hold.on = False
        manual, _ = await service.request(await env.stack(node, "other-example"), "admin-example")
        assert manual is not None
    finally:
        await service.close()


async def test_queued_backups_end_skipped_while_the_recovery_hold_lasts(env: Env) -> None:
    """Backups queued in a restored catalog (stage 11, Resolved 22), of a running round and
    by hand, are never sent while the central is held: the re-check before sending skips them
    with ``recovery_hold`` and the round item takes that reason."""
    node = await env.node()
    stack = await env.stack(node, "app-example")
    rid = await env.round([stack])
    run_id = await env.svc.run_now(rid, "admin-example")
    await env.tick()
    (round_op,) = await env.ops()
    manual, _ = await env.backups.request(await env.stack(node, "other-example"), "system")
    service = BackupService(env.rt)  # type: ignore[arg-type]
    env.rt.recovery_hold.on = True
    try:
        assert await service._start(round_op.id) is True
        assert await service._start(manual) is True
    finally:
        await service.close()
    async with env.sessions() as db:
        for op_id in (round_op.id, manual):
            stored = await db.get(Operation, op_id)
            assert stored is not None
            assert (stored.status, stored.failure_reason) == ("skipped", "recovery_hold")
    await env.tick(env.advance(seconds=10))
    (item,) = await env.items(run_id)
    assert (item.state, item.reason) == ("skipped", "recovery_hold")
    env.rt.recovery_hold.on = False
