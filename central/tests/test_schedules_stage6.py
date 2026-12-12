"""Backup rounds (stage 8) against the real stage 6 service: the per-operation queue deadline
(kept when the operation goes back to the queue), the re-check before sending
(``_round_active`` -> ``dispatch_allowed``) and the wake-up of the scheduler."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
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
