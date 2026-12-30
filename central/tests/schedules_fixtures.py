"""Helpers for the backup round tests (stage 8): a runtime with a fake channel hub, a fake
stage 6 backup service whose operations the test drives, recording alert and ping hooks. Every
value is invented (``node-example``, ``example.test``)."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock
from ferryway_central.backup.service import BackupRefusedError
from ferryway_central.db.models import Node, Operation, OperationStatus, Stack, StackKind
from ferryway_central.db.models_operations import BackupCopy, CopyKind
from ferryway_central.db.models_schedules import (
    Schedule,
    ScheduleItem,
    ScheduleRun,
    ScheduleRunItem,
    ScheduleRunLane,
)
from ferryway_central.ids import uuid7
from ferryway_central.schedule.alerting import PingOutcome, RoundStack
from ferryway_central.schedule.finish import FinishedRun
from ferryway_central.schedule.service import ScheduleService, next_run
from ferryway_central.security import crypto
from ferryway_central.security.keys import KeySet, generate_master_key
from tests.stage6 import REPO_ID, add_repository

SUCCESS_URL = "https://monitor.example.test/api/push/success-marker-token-s8"
FAILURE_URL = "https://monitor.example.test/api/push/failure-marker-token-s8"
ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]


class FakeHub:
    """Channel registry stand-in: ``up`` nodes are reachable; ``frames`` holds the last frame
    of a node whose channel is open but silent or reconnecting."""

    def __init__(self) -> None:
        self.up: set[UUID] = set()
        self.frames: dict[UUID, datetime] = {}

    def reachable(self, node_id: UUID, now: datetime | None = None) -> bool:
        return node_id in self.up

    def get(self, node_id: UUID) -> Any:
        if node_id in self.frames:
            return SimpleNamespace(last_frame_at=self.frames[node_id])
        return None


@dataclass
class RecordingAlerts:
    events: list[tuple[str, Any]] = field(default_factory=list)

    async def round_skipped(self, db: AsyncSession, round_name: str, planned_at: datetime) -> None:
        self.events.append(("round_skipped", (round_name, planned_at)))

    async def rounds_on_time(self, db: AsyncSession) -> None:
        self.events.append(("rounds_on_time", None))

    async def stacks_skipped_node_unreachable(
        self, db: AsyncSession, node: Node, stack_names: list[str]
    ) -> None:
        self.events.append(("node_unreachable", (node.name, list(stack_names))))

    async def node_back_for_rounds(self, db: AsyncSession, node_id: UUID) -> None:
        self.events.append(("node_back", node_id))

    async def backup_skipped(
        self, db: AsyncSession, stack: Stack, node_name: str | None, reason: str
    ) -> None:
        self.events.append(("backup_skipped", (stack.name, reason)))

    async def round_summary(
        self,
        db: AsyncSession,
        round_name: str,
        *,
        succeeded: int,
        failed: int,
        skipped: int,
        duration_s: int,
        stacks: Sequence[RoundStack],
    ) -> None:
        self.events.append(
            ("summary", (round_name, succeeded, failed, skipped, duration_s, list(stacks)))
        )

    def of(self, kind: str) -> list[Any]:
        return [value for k, value in self.events if k == kind]


@dataclass
class RecordingPinger:
    calls: list[tuple[str | None, bool]] = field(default_factory=list)
    result: PingOutcome = field(default_factory=lambda: PingOutcome(True, True, 1))

    async def __call__(
        self, success_url: str | None, failure_url: str | None, *, succeeded: bool
    ) -> PingOutcome:
        url = success_url if succeeded else failure_url
        if not url:
            return PingOutcome(False, True)
        self.calls.append((url, succeeded))
        return self.result


class FakeBackups:
    """Stage 6 stand-in with the ``request``/``cancel`` signatures; operations are rows the
    test moves through their states."""

    def __init__(self, runtime: "FakeRuntime") -> None:
        self.runtime = runtime
        self.refuse: dict[UUID, str] = {}
        self.requests: list[dict[str, Any]] = []
        self.cancelled: list[UUID] = []
        self.fail_after_create = False
        self.fail_before_create = False

    async def request(
        self,
        stack_id: UUID,
        requested_by: str,
        *,
        kind: CopyKind = CopyKind.MANUAL,
        schedule_id: UUID | None = None,
        retry_of: UUID | None = None,
        queue_deadline: timedelta | None = None,
        destination_id: UUID | None = None,
    ) -> tuple[UUID, bool]:
        code = self.refuse.get(stack_id)
        if code is not None:
            raise BackupRefusedError("refused", code=code)
        if self.fail_before_create:
            raise RuntimeError("database unavailable")
        now = clock.utcnow()
        async with self.runtime.session_factory() as db:
            stack = await db.get(Stack, stack_id)
            assert stack is not None
            deadline = now + (queue_deadline or timedelta(hours=12))
            op = Operation(
                type="backup",
                node_id=stack.node_id,
                stack_id=stack_id,
                status=OperationStatus.PENDING.value,
                requested_by=requested_by,
                params={"queue_deadline": deadline.isoformat()},
                deadline_at=deadline,
                created_at=now,
                copy_kind=kind.value,
                schedule_id=schedule_id,
                retry_of=retry_of,
            )
            db.add(op)
            await db.commit()
        self.requests.append(
            {"stack_id": stack_id, "kind": kind.value, "schedule_id": schedule_id, "op": op.id}
        )
        if self.fail_after_create:
            raise RuntimeError("lost answer")
        return op.id, False

    async def cancel(self, op_id: UUID) -> str:
        self.cancelled.append(op_id)
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            if op.status in ("succeeded", "failed", "cancelled", "skipped"):
                raise BackupRefusedError("ended", code="finished")
            op.cancel_requested_at = clock.utcnow()
            if op.status == OperationStatus.PENDING.value:
                op.status = OperationStatus.CANCELLED.value
                op.finished_at = clock.utcnow()
                op.failure_reason = "cancelled"
            status = op.status
            await db.commit()
        return status

    async def set(
        self,
        op_id: UUID,
        status: str,
        *,
        reason: str | None = None,
        downtime_ms: int | None = None,
        complete: bool = True,
        at: datetime | None = None,
        copy: bool | None = None,
    ) -> None:
        """Move an operation; ``copy`` records a stage 6 copy (default: when it succeeded; a
        failed restart, for example, also leaves one)."""
        now = at or clock.utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            op.status = status
            if status == "sent":
                op.sent_at = now
            elif status == "running":
                op.sent_at = op.sent_at or now
                op.started_at = now
            elif status == "unknown":
                op.unknown_since = now
            elif status in ("succeeded", "failed", "cancelled", "skipped"):
                if status != "skipped":
                    op.sent_at = op.sent_at or now - timedelta(seconds=30)
                op.finished_at = now
                op.failure_reason = reason
            stack_id = op.stack_id
            await db.commit()
        if copy if copy is not None else status == "succeeded":
            assert stack_id is not None
            await add_repository(self.runtime, stack_id)  # type: ignore[arg-type]
            async with self.runtime.session_factory() as db:
                db.add(
                    BackupCopy(
                        stack_id=stack_id,
                        repository_id=REPO_ID,
                        operation_id=op_id,
                        node_id=None,
                        kind="scheduled",
                        # One copy per data snapshot in a repository (revision 0008).
                        data_snapshot_id=op_id.hex * 2,
                        complete=complete,
                        unreadable_count=0 if complete else 2,
                        downtime_ms=downtime_ms,
                    )
                )
                await db.commit()


@dataclass
class FakeHold:
    """Recovery hold (stage 11 stand-in)."""

    on: bool = False

    async def held(self, db: AsyncSession) -> bool:
        return self.on

    async def cutoff(self, db: AsyncSession) -> datetime | None:
        return datetime.max.replace(tzinfo=UTC) if self.on else None


class FakeRuntime:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = sessions
        self.keys: KeySet | None = KeySet(generate_master_key())
        self.setup_completed = True
        self.channels = FakeHub()
        self.backups = FakeBackups(self)
        self.schedule_alerts = RecordingAlerts()
        self.round_ping = RecordingPinger()
        self.recovery_hold = FakeHold()
        self.schedules: ScheduleService | None = None


class Env:
    """A scheduler under test; ``now`` drives :func:`ferryway_central.clock.utcnow`."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], now: datetime) -> None:
        self.now = now
        self.sessions = sessions
        self.rt = FakeRuntime(sessions)
        self.svc = self.new_service()
        self.hooked: list[FinishedRun] = []

    def new_service(self) -> ScheduleService:
        svc = ScheduleService(self.rt)  # type: ignore[arg-type]
        svc.started_at = self.now - timedelta(hours=1)
        self.rt.schedules = self.svc = svc
        return svc

    @property
    def backups(self) -> FakeBackups:
        return self.rt.backups

    @property
    def alerts(self) -> RecordingAlerts:
        return self.rt.schedule_alerts

    @property
    def pinger(self) -> RecordingPinger:
        return self.rt.round_ping

    async def node(self, name: str = "node-example", *, up: bool = True) -> UUID:
        async with self.sessions() as db:
            node = Node(name=name, last_seen_at=self.now - timedelta(hours=2))
            db.add(node)
            await db.commit()
        if up:
            self.rt.channels.up.add(node.id)
        return node.id

    async def stack(self, node_id: UUID, name: str) -> UUID:
        async with self.sessions() as db:
            stack = Stack(
                node_id=node_id, key=f"compose:{name}", kind=StackKind.COMPOSE.value, name=name
            )
            db.add(stack)
            await db.commit()
        return stack.id

    async def round(
        self,
        stacks: list[UUID],
        *,
        name: str = "nightly-example",
        at: str = "02:30",
        days: list[int] | None = None,
        zone: str = "Europe/Rome",
        enabled: bool = True,
        active_since: datetime | None = None,
        success_url: str | None = None,
        failure_url: str | None = None,
    ) -> UUID:
        assert self.rt.keys is not None
        async with self.sessions() as db:
            schedule = Schedule(
                name=name,
                enabled=enabled,
                at_time=at,
                weekdays=days or ALL_DAYS,
                time_zone=zone,
                active_since=active_since or self.now,
                created_by="system",
            )
            urls = (("ping_success_url", success_url), ("ping_failure_url", failure_url))
            for column, url in urls:
                if url:
                    crypto.seal(self.rt.keys.db_secrets, schedule, column, url.encode())
            schedule.next_run_at = next_run(schedule, self.now)
            db.add(schedule)
            await db.flush()
            for position, stack_id in enumerate(stacks):
                db.add(ScheduleItem(schedule_id=schedule.id, stack_id=stack_id, position=position))
            await db.commit()
        return schedule.id

    async def tick(self, at: datetime | None = None) -> None:
        if at is not None:
            self.now = at
        await self.svc.tick(self.now)
        await idle(self.svc)

    async def runs(self, schedule_id: UUID | None = None) -> list[ScheduleRun]:
        async with self.sessions() as db:
            query = select(ScheduleRun).order_by(ScheduleRun.planned_at, ScheduleRun.created_at)
            if schedule_id is not None:
                query = query.where(ScheduleRun.schedule_id == schedule_id)
            return list(await db.scalars(query))

    async def run(self, run_id: UUID) -> ScheduleRun:
        async with self.sessions() as db:
            run = await db.get(ScheduleRun, run_id)
            assert run is not None
            return run

    async def items(self, run_id: UUID) -> list[ScheduleRunItem]:
        async with self.sessions() as db:
            return list(
                await db.scalars(
                    select(ScheduleRunItem)
                    .where(ScheduleRunItem.run_id == run_id)
                    .order_by(ScheduleRunItem.position)
                )
            )

    async def lanes(self, run_id: UUID) -> list[ScheduleRunLane]:
        async with self.sessions() as db:
            return list(
                await db.scalars(
                    select(ScheduleRunLane)
                    .where(ScheduleRunLane.run_id == run_id)
                    .order_by(ScheduleRunLane.position)
                )
            )

    async def ops(self) -> list[Operation]:
        async with self.sessions() as db:
            return list(await db.scalars(select(Operation).order_by(Operation.created_at)))

    async def open_ops(self) -> list[Operation]:
        return [o for o in await self.ops() if o.status in ("pending", "sent", "running")]

    def advance(self, **delta: float) -> datetime:
        self.now += timedelta(**delta)
        return self.now


async def idle(svc: ScheduleService, timeout: float = 5.0) -> None:
    """Wait for the service's background tasks (pings, hooks) to end."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while svc._tasks and loop.time() < deadline:
        await asyncio.wait(set(svc._tasks), timeout=0.05)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)  # type: ignore[misc]


__all__ = ["Env", "FakeBackups", "FakeRuntime", "idle", "utc", "uuid7"]
