"""The backup rounds service (stage 8): the scheduler loop, the run engine and the run API.

Scheduler (design, "Scheduler"): a tick every 10 s, plus :meth:`ScheduleService.wake` on round
changes and stage 6 operation transitions. One tick:

1. ``now``; more than 120 s since the end of the previous tick is a stall: runs from then on
   count as missed with reason ``central_stalled`` until ``now`` (the first tick after a start
   uses ``central_off``). A run found due more than 120 s after its time (after a long tick) is
   missed too: a run starts at most 120 s late.
2. For every enabled round, :func:`~ferryway_central.schedule.times.check_runs` on
   ``(max(checked_until, active_since), now]`` with ``running_since`` = the instant the loop
   started (or resumed after a stall). Missed runs are recorded ``skipped`` with one
   ``round_skipped`` hook call each, never started (owner decision of 10 Dec: no grace); due runs
   are inserted ``running``. The unique index on ``(schedule_id, planned_at)`` makes a double
   fire impossible. ``checked_until`` and ``next_run_at`` move on. All in one transaction.
3. Every running run advances (:mod:`ferryway_central.schedule.runs`), in short transactions of
   its own.

Only the process holding the instance lease runs this (specification: one process follows the
times). Nothing runs in setup mode: the tick waits for the master key. While the rounds are held
after a recovery (``Runtime.recovery_hold``, :mod:`ferryway_central.recovery.hold`), runs that
come due are recorded ``skipped`` (``recovery_hold``) and "run now" is refused.
"""

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models_schedules import (
    PingKind,
    PingStatus,
    RunStatus,
    RunTrigger,
    Schedule,
    ScheduleItem,
    ScheduleRun,
    ScheduleScope,
)
from ferryway_central.schedule import model as sm
from ferryway_central.schedule.finish import AfterRunHook, Finisher
from ferryway_central.schedule.runs import RunEngine
from ferryway_central.schedule.times import ScheduleTimes, check_runs, next_run_after
from ferryway_central.stacks.errors import StackError

if TYPE_CHECKING:
    from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

_WAKE_MIN_GAP = 1.0
"""Seconds between two ticks caused by wake-ups (a burst of stage 6 transitions)."""
_CLOSE_WAIT = 30.0
"""Seconds :meth:`ScheduleService.close` waits for the tick in progress and the after-run
hooks, together."""


class ScheduleError(StackError):
    """A refused request about rounds; ``code`` and ``status`` for the API."""


def times_of(schedule: Schedule) -> ScheduleTimes:
    return ScheduleTimes.parse(schedule.at_time, schedule.weekdays, schedule.time_zone)


def next_run(schedule: Schedule, now: datetime) -> datetime | None:
    """Next run of an enabled round (None when disabled, deleted or broken)."""
    if not schedule.enabled or schedule.deleted_at is not None:
        return None
    try:
        return next_run_after(times_of(schedule), now)
    except ValueError:
        return None


async def stack_deleted(db: AsyncSession, stack_id: UUID, now: datetime | None = None) -> None:
    """Stage 4 removed a stack: it leaves every round; a round left without stacks is
    disabled (Resolved 19: an enabled round has at least one stack). Caller commits."""
    now = now or utcnow()
    schedule_ids = list(
        await db.scalars(select(ScheduleItem.schedule_id).where(ScheduleItem.stack_id == stack_id))
    )
    await db.execute(delete(ScheduleItem).where(ScheduleItem.stack_id == stack_id))
    for schedule_id in schedule_ids:
        rest = list(
            await db.scalars(
                select(ScheduleItem)
                .where(ScheduleItem.schedule_id == schedule_id)
                .order_by(ScheduleItem.position)
            )
        )
        for position, item in enumerate(rest):
            item.position = position
        schedule = await db.get(Schedule, schedule_id)
        if schedule is not None and schedule.deleted_at is None:
            schedule.updated_at = now
            scope = await db.get(ScheduleScope, schedule_id)
            whole_node = scope is not None and scope.node_id is not None
            if not rest and schedule.enabled and not whole_node:
                schedule.enabled = False
                schedule.next_run_at = None
                await audit.record(
                    db,
                    action="schedule.update",
                    target=f"schedule:{schedule.id}",
                    detail={"change": "auto_disabled_empty", "stack": str(stack_id)},
                    at=now,
                )


class ScheduleService:
    def __init__(self, runtime: "Runtime") -> None:
        self.runtime = runtime
        self.engine = RunEngine(self)
        self.finisher = Finisher(self)
        self.hooks: list[AfterRunHook] = []
        self.started_at = utcnow()
        """When this process started following the rounds (reconnect allowance of nodes)."""
        self._lock = asyncio.Lock()
        self._own_runs: set[UUID] = set()
        """Runs created by "run now" in this process (never interrupted by :meth:`startup`)."""
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._hook_tasks: set[asyncio.Task[Any]] = set()
        self._running_since: datetime | None = None
        self._missed_reason = sm.CENTRAL_OFF
        self._last_tick: datetime | None = None
        self._last_purge: datetime | None = None
        self._started = False
        self._closed = False

    # --- hooks and tasks --------------------------------------------------------------------

    def after_run(self, hook: AfterRunHook) -> None:
        """Register a callback run after every closed run, in registration order (the lifespan
        registers stage 9 retention ``forget`` first, then the stage 11 catalog copy)."""
        self.hooks.append(hook)

    def spawn(self, coro: Coroutine[Any, Any, Any], *, hook: bool = False) -> asyncio.Task[Any]:
        """Run ``coro`` in the background; ``hook``: an after-run hook task, which
        :meth:`close` lets end within its time limit instead of cancelling it at once."""

        async def guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("round background task failed")

        task = asyncio.ensure_future(guard())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if hook:
            self._hook_tasks.add(task)
            task.add_done_callback(self._hook_tasks.discard)
        return task

    async def close(self) -> None:
        """Stop following the rounds: no new tick starts, the tick in progress ends first (it
        is never cancelled inside a session), the background pings are cancelled, and the
        after-run hooks (stage 9 ``forget``, the catalog copy) may end; all within
        :data:`_CLOSE_WAIT` seconds, then what is left is cancelled. The next start sends the
        pings and runs the hooks again."""
        self._closed = True
        self._wake.set()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CLOSE_WAIT
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._lock.acquire(), _CLOSE_WAIT)
            self._lock.release()
        # Each task is cancelled once and awaited before anything else is cancelled.
        others = list(self._tasks - self._hook_tasks)
        for task in others:
            task.cancel()
        for task in others:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        hooks = set(self._hook_tasks)
        if hooks:
            await asyncio.wait(hooks, timeout=max(0.0, deadline - loop.time()))
        left = [task for task in self._tasks if not task.done()]
        for task in left:
            task.cancel()
        for task in left:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def wake(self) -> None:
        """Ask for a tick soon (round changes, stage 6 operation transitions)."""
        self._wake.set()

    async def queue_wait(self, db: AsyncSession) -> timedelta:
        minutes: int = await settings_store.get(db, sm.QUEUE_WAIT_MINUTES)
        return timedelta(minutes=minutes)

    # --- startup and loop -------------------------------------------------------------------

    def _ready(self) -> bool:
        return self.runtime.keys is not None and self.runtime.setup_completed

    async def startup(self) -> None:
        """Specification, central start steps 4 and 5, after stage 6 marked its sent and
        running operations ``unknown`` and before the agent port accepts connections:
        interrupted runs, pending pings and hooks, then the first tick (missed runs).

        After a setup the loop runs it once the setup completed; a "run now" may come first:
        the runs this service created are not interrupted (``_own_runs``)."""
        if not self._ready():
            return
        now = utcnow()
        self.started_at = now
        async with self._lock:
            waiting = await self.engine.interrupt(now, keep=frozenset(self._own_runs))
            from ferryway_central.backup.service import BackupRefusedError

            for item_id, op_id in waiting:
                if self.runtime.backups is not None:
                    with contextlib.suppress(BackupRefusedError):
                        await self.runtime.backups.cancel(op_id)
                await self.engine.restarted(item_id, now)
        await self.finisher.recover(now)
        self._started = True
        await self.tick(now)

    async def run(self) -> None:
        """Background loop: sleeps first, then ticks (every 10 s or on a wake-up)."""
        loop = asyncio.get_running_loop()
        last = loop.time()
        while not self._closed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), sm.TICK.total_seconds())
            gap = _WAKE_MIN_GAP - (loop.time() - last)
            if gap > 0 and not self._closed:
                await asyncio.sleep(gap)
            if self._closed:
                return
            self._wake.clear()
            last = loop.time()
            try:
                if not self._started and self._ready():
                    await self.startup()
                else:
                    await self.tick()
            except Exception:
                log.exception("round scheduler tick failed")

    async def tick(self, now: datetime | None = None) -> None:
        if not self._ready() or self._closed:
            return
        async with self._lock:
            if self._closed:
                return
            now = now or utcnow()
            if self._running_since is None:
                self._running_since = now
                self._missed_reason = sm.CENTRAL_OFF
            elif self._last_tick is not None and now - self._last_tick > sm.STALL:
                log.warning(
                    "the round scheduler did not run for %d s: rounds due meanwhile are skipped",
                    int((now - self._last_tick).total_seconds()),
                )
                self._running_since = now
                self._missed_reason = sm.CENTRAL_STALLED
            if self._last_tick is None or now > self._last_tick:
                self._last_tick = now
            pings = await self._fire(now)
            for run_id in pings:
                self.spawn(self.finisher.send_ping(run_id))
            await self.engine.advance_all(now)
            if self._last_purge is None or now - self._last_purge >= sm.PURGE_EVERY:
                self._last_purge = now
                await self.purge(now)
            # A long tick (many hand-overs, a slow database) is not a stall: the gap counts
            # from its end. A run that came due meanwhile starts at the next tick if it is at
            # most STALL late; an older one is missed (_fire), never started late.
            end = utcnow()
            if end > self._last_tick:
                self._last_tick = end

    # --- fire -------------------------------------------------------------------------------

    async def _scheduled_exists(self, db: AsyncSession, run: ScheduleRun) -> bool:
        exists = await db.scalar(
            select(ScheduleRun.id).where(
                ScheduleRun.schedule_id == run.schedule_id,
                ScheduleRun.trigger_kind == RunTrigger.SCHEDULED.value,
                ScheduleRun.planned_at == run.planned_at,
            )
        )
        return exists is not None

    async def _insert_run(self, db: AsyncSession, run: ScheduleRun) -> bool:
        """Insert a scheduled run unless one exists for that round and time. The pre-check
        avoids a savepoint in the usual case; the unique index decides a race the pre-check
        cannot see (in a savepoint, so the rest of the fire transaction goes on)."""
        if await self._scheduled_exists(db, run):
            return False
        try:
            async with db.begin_nested():
                db.add(run)
                await db.flush()
        except IntegrityError:
            return False
        return True

    async def _fire(self, now: datetime) -> list[UUID]:
        """Steps 1-5 of the tick in one transaction; returns the runs whose ping is due."""
        assert self._running_since is not None
        pings: list[UUID] = []
        async with self.runtime.session_factory() as db:
            rounds = list(
                await db.scalars(
                    select(Schedule)
                    .where(Schedule.enabled.is_(True), Schedule.deleted_at.is_(None))
                    .order_by(Schedule.created_at)
                )
            )
            if not rounds:
                await db.commit()
                return pings
            checked = await settings_store.get(db, sm.CHECKED_UNTIL)
            cap = await settings_store.get(db, sm.MAX_PARALLEL_NODES)
            held = await self.runtime.recovery_hold.held(db)
            started = False
            for schedule in rounds:
                try:
                    times = times_of(schedule)
                except ValueError:
                    log.error("round %s has an invalid time or zone: not checked", schedule.id)
                    continue
                last = schedule.active_since
                if checked is not None and checked > last:
                    last = checked
                found = check_runs(times, last, now, self._running_since)
                missed = [(at, self._missed_reason) for at in found.missed]
                due = list(found.due)
                # Due more than STALL ago (only after a long tick): missed, not started late.
                missed += [(at, sm.CENTRAL_STALLED) for at in due if now - at > sm.STALL]
                due = [at for at in due if now - at <= sm.STALL]
                if len(due) > 1:  # only after a clock jump: the latest starts
                    missed += [(at, sm.CENTRAL_STALLED) for at in due[:-1]]
                    due = due[-1:]
                if held:  # recovery hold: recorded, never started late (no grace)
                    missed += [(at, sm.RECOVERY_HOLD) for at in due]
                    due = []
                missed = missed[-sm.MISSED_PER_CHECK :]
                pings += await self._record_missed(db, schedule, missed, now, ping=not held)
                for at in due:
                    run = ScheduleRun(
                        schedule_id=schedule.id,
                        trigger_kind=RunTrigger.SCHEDULED.value,
                        planned_at=at,
                        status=RunStatus.RUNNING.value,
                        requested_by=audit.SYSTEM,
                        max_parallel_nodes=cap,
                        ping_status=PingStatus.NONE.value,
                    )
                    if await self._insert_run(db, run):
                        started = True
                        await audit.record(
                            db,
                            action="schedule_run.request",
                            actor=audit.SYSTEM,
                            target=f"schedule:{schedule.id}",
                            detail={"run": str(run.id), "trigger": "scheduled"},
                            at=now,
                        )
                schedule.next_run_at = next_run_after(times, now)
            if started:
                newest = await db.scalar(
                    select(func.max(ScheduleRun.finished_at)).where(
                        ScheduleRun.status == RunStatus.SKIPPED.value
                    )
                )
                if newest is None or now - newest >= sm.ON_TIME_MIN_ALERT_AGE:
                    await self.runtime.schedule_alerts.rounds_on_time(db)
            if checked is None or now > checked:
                await settings_store.set_value(db, sm.CHECKED_UNTIL, now)
            await db.commit()
        return pings

    async def _record_missed(
        self,
        db: AsyncSession,
        schedule: Schedule,
        missed: list[tuple[datetime, str]],
        now: datetime,
        *,
        ping: bool = True,
    ) -> list[UUID]:
        """Missed runs: ``skipped``, audited, alerted; the newest calls the failure URL once
        (Resolved 17); the success URL is never called for them. ``ping=False`` during a
        recovery hold: the old central may still be pinging the same monitor."""
        recorded: list[ScheduleRun] = []
        for at, reason in missed:
            run = ScheduleRun(
                schedule_id=schedule.id,
                trigger_kind=RunTrigger.SCHEDULED.value,
                planned_at=at,
                status=RunStatus.SKIPPED.value,
                reason=reason,
                requested_by=audit.SYSTEM,
                max_parallel_nodes=0,
                finished_at=now,
                hooks_done_at=now,
                ping_status=PingStatus.NONE.value,
            )
            if not await self._insert_run(db, run):
                continue
            recorded.append(run)
            await audit.record(
                db,
                action="schedule_run.skip",
                outcome="failure",
                actor=audit.SYSTEM,
                target=f"schedule:{schedule.id}",
                detail={"run": str(run.id), "planned_at": at.isoformat(), "reason": reason},
                at=now,
            )
            await self.runtime.schedule_alerts.round_skipped(db, schedule.name, at)
        if ping and recorded and schedule.ping_failure_url is not None:
            last = recorded[-1]
            last.ping_kind = PingKind.FAILURE.value
            last.ping_status = PingStatus.PENDING.value
            return [last.id]
        return []

    # --- runs -------------------------------------------------------------------------------

    async def runs_in_progress(self) -> int:
        """Runs still ``running`` (the stage 9 maintenance window waits for them)."""
        async with self.runtime.session_factory() as db:
            count = await db.scalar(
                select(func.count())
                .select_from(ScheduleRun)
                .where(ScheduleRun.status == RunStatus.RUNNING.value)
            )
            await db.commit()
        return int(count or 0)

    async def busy(self) -> bool:
        """True while a run is in progress (stage 9 ``RoundsGate.busy``)."""
        return await self.runs_in_progress() > 0

    async def wait_idle(self, timeout: float | None = None) -> None:
        """Return when no run is in progress; :class:`TimeoutError` when ``timeout`` (seconds)
        passed first. Owner decision of 10 Dec: the maintenance window waits for the rounds in
        progress. With :meth:`busy`, the service is the stage 9 ``RoundsGate`` as it is
        (``runtime.rounds_gate = runtime.schedules``)."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while await self.runs_in_progress():
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError("rounds still in progress")
            pause = sm.IDLE_POLL.total_seconds()
            if deadline is not None:
                pause = max(0.0, min(pause, deadline - loop.time()))
            await asyncio.sleep(pause)

    async def run_now(self, schedule_id: UUID, requested_by: str) -> UUID:
        """ "Run now" (Resolved 12): a manual run of the whole list, also for a disabled
        round. Refused while a run of that round is running."""
        async with self._lock:
            now = utcnow()
            async with self.runtime.session_factory() as db:
                schedule = await db.get(Schedule, schedule_id)
                if schedule is None:
                    raise ScheduleError("round not found", status=404, code="not_found")
                if schedule.deleted_at is not None:
                    raise ScheduleError("the round was deleted", code="schedule_deleted")
                if await self.runtime.recovery_hold.held(db):
                    raise ScheduleError(
                        "rounds are suspended until an administrator confirms that the old "
                        "central is off",
                        code=sm.RECOVERY_HOLD,
                    )
                busy = await db.scalar(
                    select(ScheduleRun.id).where(
                        ScheduleRun.schedule_id == schedule_id,
                        ScheduleRun.status == RunStatus.RUNNING.value,
                    )
                )
                if busy is not None:
                    raise ScheduleError(
                        "a run of this round is in progress", code="run_in_progress"
                    )
                count = await db.scalar(
                    select(func.count())
                    .select_from(ScheduleItem)
                    .where(ScheduleItem.schedule_id == schedule_id)
                )
                if not count:
                    raise ScheduleError(
                        "the round has no stacks", status=422, code="empty_schedule"
                    )
                run = ScheduleRun(
                    schedule_id=schedule_id,
                    trigger_kind=RunTrigger.MANUAL.value,
                    planned_at=now,
                    status=RunStatus.RUNNING.value,
                    requested_by=requested_by,
                    max_parallel_nodes=await settings_store.get(db, sm.MAX_PARALLEL_NODES),
                    ping_status=PingStatus.NONE.value,
                )
                db.add(run)
                await db.commit()
                self._own_runs.add(run.id)
        self.wake()
        return run.id

    async def cancel_run(self, run_id: UUID) -> None:
        """Pending items are cancelled, queued operations cancelled through stage 6; sent and
        running operations are not touched (each can be cancelled on the Activity page)."""
        from ferryway_central.backup.service import BackupRefusedError

        async with self._lock:
            async with self.runtime.session_factory() as db:
                run = await db.get(ScheduleRun, run_id)
                if run is None:
                    raise ScheduleError("run not found", status=404, code="not_found")
                if run.status != RunStatus.RUNNING.value:
                    raise ScheduleError("the run has already ended", code="finished")
                await db.commit()
            queued = await self.engine.cancel(run_id, utcnow())
            for op_id in queued:
                if self.runtime.backups is not None:
                    with contextlib.suppress(BackupRefusedError):
                        await self.runtime.backups.cancel(op_id)
        self.wake()

    async def purge(self, now: datetime | None = None) -> int:
        """Runs older than 180 days (with their lanes and items) are deleted."""
        now = now or utcnow()
        async with self.runtime.session_factory() as db:
            result = await db.execute(
                delete(ScheduleRun).where(
                    ScheduleRun.created_at < now - sm.RETENTION,
                    ScheduleRun.status != RunStatus.RUNNING.value,
                )
            )
            await db.commit()
        count = int(getattr(result, "rowcount", 0) or 0)
        if count:
            log.info("purged %d round runs older than 180 days", count)
        return count
