"""End of a run (stage 8 design, "End of run" and "Close").

The run closes in the tick where every item is final, or only ``unknown`` items remain and each
has been ``unknown`` for 60 minutes. The closing transaction writes the status, the counts, the
audit entry and the summary alert, and decides the heartbeat ping. After the commit two
background tasks run, never inside the scheduler tick: one sends the ping, the other runs the
after-run hooks one after the other (stage 9 retention ``forget``, then the stage 11 catalog
copy).

Ping rule (owner decision of 10 Dec): the success URL only when every stack succeeded with a
complete copy (owner decision of 11 Dec: an incomplete copy makes the round not succeeded,
Resolved 11; a backup that succeeded with no copy recorded counts as failed too); a
``partial`` or ``failed`` run calls the failure URL when set; a cancelled run, or a run whose
round was deleted, calls nothing. A missed run calls the failure URL once per
round and check (Resolved 17). Nothing is called while the rounds are held after a recovery
(Resolved 33).
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Outcome
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.db.models_schedules import (
    ItemState,
    LaneState,
    PingKind,
    PingStatus,
    RunStatus,
    Schedule,
    ScheduleRun,
    ScheduleRunItem,
    ScheduleRunLane,
)
from ferryway_central.schedule import model as sm
from ferryway_central.schedule.alerting import RoundStack
from ferryway_central.schedule.runs import FINAL_ITEM
from ferryway_central.security import crypto

if TYPE_CHECKING:
    from ferryway_central.schedule.service import ScheduleService

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FinishedRun:
    """What an after-run hook receives. ``copied_stack_ids``: stacks of the run whose operation
    (or its stale-lock retry) recorded a stage 6 copy, whatever the outcome (a failed restart
    still leaves a copy); the stage 9 retention ``forget`` works on them."""

    run_id: UUID
    schedule_id: UUID
    status: str
    copied_stack_ids: tuple[UUID, ...]


AfterRunHook = Callable[[FinishedRun], Awaitable[None]]


def good(item: ScheduleRunItem) -> bool:
    """Succeeded with a complete copy. Owner decision of 11 Dec: an incomplete copy
    (unreadable files) makes the round not succeeded, so it counts as failed. A backup that
    succeeded with no copy recorded (a malformed or reused snapshot id) counts as failed too:
    the success heartbeat never goes out without a copy."""
    return item.state == ItemState.SUCCEEDED.value and item.complete is True


def run_status(items: list[ScheduleRunItem], cancelled: bool) -> RunStatus:
    """``cancelled`` when a cancel was requested; ``succeeded`` when every item succeeded with
    a complete copy; ``failed`` when none did; ``partial`` otherwise."""
    if cancelled:
        return RunStatus.CANCELLED
    good_count = sum(1 for i in items if good(i))
    if items and good_count == len(items):
        return RunStatus.SUCCEEDED
    if good_count == 0:
        return RunStatus.FAILED
    return RunStatus.PARTIAL


def _outcome(item: ScheduleRunItem) -> str:
    if item.state == ItemState.SUCCEEDED.value and item.complete is False:
        return "incomplete"
    if item.state == ItemState.SUCCEEDED.value and item.complete is None:
        return ItemState.FAILED.value  # no copy recorded
    return item.state


class Finisher:
    def __init__(self, service: "ScheduleService") -> None:
        self.service = service
        self.runtime = service.runtime

    async def maybe_close(self, run_id: UUID, now: datetime) -> bool:
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is None or run.status != RunStatus.RUNNING.value or run.started_at is None:
                return False
            items = list(
                await db.scalars(
                    select(ScheduleRunItem)
                    .where(ScheduleRunItem.run_id == run_id)
                    .order_by(ScheduleRunItem.position)
                )
            )
            open_items = [i for i in items if i.state not in FINAL_ITEM]
            if any(i.state != ItemState.UNKNOWN.value for i in open_items):
                return False
            if any(now - (i.unknown_since or now) < sm.UNKNOWN_CLOSE_AFTER for i in open_items):
                return False
            for lane in await db.scalars(
                select(ScheduleRunLane).where(ScheduleRunLane.run_id == run_id)
            ):
                if lane.state in (LaneState.WAITING.value, LaneState.ACTIVE.value):
                    lane.state = LaneState.DONE.value
                    lane.finished_at = now
            schedule = await db.get(Schedule, run.schedule_id)
            await self._close(db, run, schedule, items, now)
            ping = run.ping_status == PingStatus.PENDING.value
            await db.commit()
        if ping:
            self.service.spawn(self.send_ping(run_id))
        self.service.spawn(self.run_hooks(run_id), hook=True)
        return True

    async def give_up(self, run_id: UUID, now: datetime) -> bool:
        """A run that could not start (its snapshot of stacks failed on every tick for
        :data:`~ferryway_central.schedule.model.START_GIVE_UP`) is recorded ``skipped``
        (``start_failed``) like a missed run: audited, one ``round_skipped`` alert, the failure
        URL called, never started late. A run that started is left to the close rule."""
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if (
                run is None
                or run.status != RunStatus.RUNNING.value
                or run.started_at is not None
                or now - run.created_at < sm.START_GIVE_UP
            ):
                await db.commit()
                return False
            schedule = await db.get(Schedule, run.schedule_id)
            run.status = RunStatus.SKIPPED.value
            run.reason = sm.START_FAILED
            run.finished_at = now
            run.hooks_done_at = now
            run.ping_status = PingStatus.NONE.value
            await audit.record(
                db,
                action="schedule_run.skip",
                outcome="failure",
                actor=audit.SYSTEM,
                target=f"schedule:{run.schedule_id}",
                detail={
                    "run": str(run.id),
                    "planned_at": run.planned_at.isoformat(),
                    "reason": sm.START_FAILED,
                },
                at=now,
            )
            name = schedule.name if schedule is not None else ""
            await self.runtime.schedule_alerts.round_skipped(db, name, run.planned_at)
            ping = (
                schedule is not None
                and schedule.deleted_at is None
                and schedule.ping_failure_url is not None
                and not await self.runtime.recovery_hold.held(db)
            )
            if ping:
                run.ping_kind = PingKind.FAILURE.value
                run.ping_status = PingStatus.PENDING.value
            await db.commit()
        log.error("round run %s could not start: recorded as skipped", run_id)
        if ping:
            self.service.spawn(self.send_ping(run_id))
        return True

    async def _close(
        self,
        db: AsyncSession,
        run: ScheduleRun,
        schedule: Schedule | None,
        items: list[ScheduleRunItem],
        now: datetime,
    ) -> None:
        status = run_status(items, run.cancel_requested_at is not None)
        run.status = status.value
        run.finished_at = now
        states = [i.state for i in items]
        incomplete = sum(1 for i in items if i.state == ItemState.SUCCEEDED.value and not good(i))
        run.count_succeeded = states.count(ItemState.SUCCEEDED.value) - incomplete
        run.count_failed = states.count(ItemState.FAILED.value) + incomplete
        run.count_skipped = states.count(ItemState.SKIPPED.value)
        run.count_cancelled = states.count(ItemState.CANCELLED.value)
        run.count_unknown = states.count(ItemState.UNKNOWN.value)
        kind: PingKind | None = None
        if status == RunStatus.SUCCEEDED:
            kind = PingKind.SUCCESS
        elif status in (RunStatus.PARTIAL, RunStatus.FAILED):
            kind = PingKind.FAILURE
        set_url = None
        # No ping while the rounds are held after a recovery (the old central may still be
        # pinging the same monitor), nor for a deleted round.
        if kind is not None and await self.runtime.recovery_hold.held(db):
            kind = None
        if schedule is not None and schedule.deleted_at is None and kind is not None:
            set_url = (
                schedule.ping_success_url if kind == PingKind.SUCCESS else schedule.ping_failure_url
            )
        if kind is not None and set_url is not None:
            run.ping_kind = kind.value
            run.ping_status = PingStatus.PENDING.value
        else:
            run.ping_status = PingStatus.NONE.value
        name = schedule.name if schedule is not None else ""
        await audit.record(
            db,
            action="schedule_run.finish",
            outcome=Outcome.SUCCESS if status == RunStatus.SUCCEEDED else Outcome.FAILURE,
            actor=audit.SYSTEM,
            target=f"schedule:{run.schedule_id}",
            detail={
                "run": str(run.id),
                "status": status.value,
                "succeeded": run.count_succeeded,
                "failed": run.count_failed + run.count_unknown,
                "skipped": run.count_skipped + run.count_cancelled,
            },
            at=now,
        )
        started = run.started_at or now
        await self.runtime.schedule_alerts.round_summary(
            db,
            name,
            succeeded=run.count_succeeded,
            failed=run.count_failed + run.count_unknown,
            skipped=run.count_skipped + run.count_cancelled,
            duration_s=max(0, round((now - started).total_seconds())),
            stacks=[
                RoundStack(
                    name=i.stack_name,
                    outcome=_outcome(i),
                    duration_s=i.duration_s or 0,
                    downtime_s=i.downtime_s or 0,
                )
                for i in items[: sm.SUMMARY_MAX_STACKS]
            ],
        )

    # --- ping -------------------------------------------------------------------------------

    async def send_ping(self, run_id: UUID) -> None:
        """Call the run's ping URL (background task) and record the outcome."""
        keys = self.runtime.keys
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is None or run.ping_status != PingStatus.PENDING.value or keys is None:
                return
            schedule = await db.get(Schedule, run.schedule_id)
            succeeded = run.ping_kind == PingKind.SUCCESS.value
            column = "ping_success_url" if succeeded else "ping_failure_url"
            url: str | None = None
            # A round deleted after the close (its URLs are cleared) or a URL removed since:
            # nothing to call.
            gone = (
                schedule is None or schedule.deleted_at is not None or not getattr(schedule, column)
            )
            if schedule is not None and not gone:
                try:
                    url = crypto.unseal(keys.db_secrets, schedule, column).decode()
                except crypto.DecryptionError:
                    log.error("the ping URL of round %s cannot be decrypted", schedule.id)
            await db.commit()
        if gone:
            await self._record_ping(run_id, PingStatus.NONE, None, 0)
            return
        if url is None:
            await self._record_ping(run_id, PingStatus.FAILED, "not_readable", 0)
            return
        try:
            result = await self.runtime.round_ping(
                url if succeeded else None, None if succeeded else url, succeeded=succeeded
            )
        except Exception as err:  # never the URL: only the type
            log.error("heartbeat ping failed: unexpected %s", type(err).__name__)
            await self._record_ping(run_id, PingStatus.FAILED, "other", 1)
            return
        if not result.called:
            await self._record_ping(run_id, PingStatus.NONE, None, 0)
        elif result.ok:
            await self._record_ping(run_id, PingStatus.SENT, None, result.attempts)
        else:
            await self._record_ping(
                run_id, PingStatus.FAILED, (result.error or "other")[:64], result.attempts
            )

    async def _record_ping(
        self, run_id: UUID, status: PingStatus, error: str | None, attempts: int
    ) -> None:
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is not None:
                run.ping_status = status.value
                run.ping_error = error
                run.ping_attempts = attempts
                run.ping_at = utcnow()
            await db.commit()

    # --- hooks ------------------------------------------------------------------------------

    async def run_hooks(self, run_id: UUID) -> None:
        """The after-run hooks in their order, once; a failing hook does not stop the next."""
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is None or run.hooks_done_at is not None:
                return
            if run.status in (RunStatus.RUNNING.value, RunStatus.SKIPPED.value):
                return
            ops = select(ScheduleRunItem.operation_id).where(ScheduleRunItem.run_id == run_id)
            firsts = select(ScheduleRunItem.first_operation_id).where(
                ScheduleRunItem.run_id == run_id
            )
            copied = tuple(
                await db.scalars(
                    select(BackupCopy.stack_id)
                    .where(
                        or_(BackupCopy.operation_id.in_(ops), BackupCopy.operation_id.in_(firsts))
                    )
                    .distinct()
                    .order_by(BackupCopy.stack_id)
                )
            )
            done = FinishedRun(run.id, run.schedule_id, run.status, copied)
            await db.commit()
        from ferryway_central.schedule import hooks as registry

        for hook in (*registry.registered(), *self.service.hooks):
            try:
                await hook(done)
            except Exception:
                log.exception("an after-run hook of round run %s failed", run_id)
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is not None:
                run.hooks_done_at = utcnow()
            await db.commit()

    async def recover(self, now: datetime) -> None:
        """Startup: pings left pending are sent when the run ended less than 30 minutes ago,
        otherwise ``expired``; closed runs without ``hooks_done_at`` run their hooks again."""
        send: list[UUID] = []
        hooks: list[UUID] = []
        async with self.runtime.session_factory() as db:
            for run in await db.scalars(
                select(ScheduleRun).where(ScheduleRun.ping_status == PingStatus.PENDING.value)
            ):
                ended = run.finished_at or run.created_at
                if now - ended < sm.PING_PENDING_MAX_AGE:
                    send.append(run.id)
                else:
                    run.ping_status = PingStatus.EXPIRED.value
                    run.ping_at = now
            hooks = list(
                await db.scalars(
                    select(ScheduleRun.id).where(
                        ScheduleRun.hooks_done_at.is_(None),
                        ScheduleRun.status.not_in(
                            (RunStatus.RUNNING.value, RunStatus.SKIPPED.value)
                        ),
                    )
                )
            )
            await db.commit()
        for run_id in send:
            self.service.spawn(self.send_ping(run_id))
        for run_id in hooks:
            self.service.spawn(self.run_hooks(run_id), hook=True)
