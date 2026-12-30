"""The central-side maintenance runner (stage 9 design, "Maintenance window and passes",
"After a round", "Locks").

Maintenance operations are ordinary ``operations`` rows of types ``maintenance`` (a window job,
the parent), ``forget``, ``prune`` and ``check``, with a null ``node_id``: they never go to an
agent (stage 4 and stage 6 dispatchers and startup rules filter by type). Two lanes:

- quick: forget after a round, "apply now", a delete by hand, an unknown snapshot deleted; one
  worker, so a forget after a round never waits behind a long check;
- heavy: the window jobs and the manual prune and check; ``maintenance.parallel`` workers.

A window job holds the repository lock (:mod:`.locks`) across forget, prune and check, so no
backup slips in between and the check verifies what prune left; its three children carry
``parent_id`` and take no lock. A refused lock defers the job (every 10 minutes; quick lane up to
6 h, window jobs until the pass deadline), never forces it.

The window (default Sunday 05:00, installation time zone) opens a pass, which waits for the
rounds in progress (stage 8, :class:`~ferryway_central.maintenance.hooks.RoundsGate`), then
queues one job per repository (never-checked first, then checked longest ago) and one check per
catalog repository. Between jobs, no new job starts while a round runs. A window missed while
the central was off runs once, 10 minutes after startup, when it is less than 6 days old.

After a restore from the catalog (stage 11 recovery hold, :mod:`ferryway_central.recovery.hold`)
forget, prune and checks are refused until an administrator confirms that the old central is
off, an open pass waits for that confirmation as it waits for the rounds, and a job already
queued is deferred. A check is not read-only for the repository: it takes restic's lock and,
on a lock it finds, runs ``unlock --remove-all``, which could remove a live lock of the old
central or of its nodes.

At startup, maintenance operations left running become ``failed`` (``interrupted``): the
central knows its child process ended. Their locks are freed and the next command on their
repository first removes restic's stale lock.
"""

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, loops, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus, PortainerInstance
from ferryway_central.db.models_destinations import (
    Destination,
    DestinationStatus,
    Repository,
    RepositoryStatus,
)
from ferryway_central.db.models_maintenance import (
    MaintenancePass,
    PassState,
    PassTrigger,
    RepositoryCheckState,
)
from ferryway_central.db.models_operations import (
    BackupCopy,
    CopyStatus,
    OperationLog,
    OperationStep,
    ResourceLock,
    StepState,
)
from ferryway_central.db.models_portainer_backup import STORED, PortainerBackup
from ferryway_central.maintenance import check as checks
from ferryway_central.maintenance import forget as forgets
from ferryway_central.maintenance import prune as prunes
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import settings as ms
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.maintenance.locks import BusyError, hold
from ferryway_central.moves.service import TYPE_CHANGE
from ferryway_central.recovery import hold as recovery_hold
from ferryway_central.runtime import Runtime
from ferryway_central.schedule import ScheduleTimes, check_runs, next_run_after

log = logging.getLogger(__name__)

TYPE_MAINTENANCE = "maintenance"
TYPE_FORGET = "forget"
TYPE_PRUNE = "prune"
TYPE_CHECK = "check"
CENTRAL_TYPES = (TYPE_MAINTENANCE, TYPE_FORGET, TYPE_PRUNE, TYPE_CHECK)
PURGED_TYPES = (*CENTRAL_TYPES, TYPE_CHANGE, "copy.second")
"""Central operations the hourly purge removes 180 days after they ended: the maintenance
ones and the destination changes (owner decision of 11 Dec), which no other purge covers."""
CHILD_STEPS = ((TYPE_FORGET, 1), (TYPE_PRUNE, 2), (TYPE_CHECK, 3))
OLD_COPIES = "old_copies"
"""Job kind and ``forget`` trigger of the removal of the copies a destination change left on
an old destination (owner decision of 15 Dec)."""

TICK = timedelta(seconds=30)
BUSY_RETRY = timedelta(minutes=10)
QUICK_GIVE_UP = timedelta(hours=6)
HEAVY_GIVE_UP = timedelta(hours=6)
AFTER_ROUND_WAIT = timedelta(minutes=10)
LATE_DELAY = timedelta(minutes=10)
LATE_MAX_AGE = timedelta(days=6)
HISTORY = timedelta(days=180)
PURGE_EVERY = timedelta(hours=1)
OPEN_PASS = (PassState.WAITING_FOR_ROUNDS.value, PassState.RUNNING.value)
OPEN_OPS = (OperationStatus.PENDING.value, OperationStatus.RUNNING.value)
FINAL_OPS = (
    OperationStatus.SUCCEEDED.value,
    OperationStatus.FAILED.value,
    OperationStatus.CANCELLED.value,
    OperationStatus.SKIPPED.value,
)


async def old_copies_destination_problem(db: AsyncSession, repository_id: UUID) -> str | None:
    """Why the copies on this repository's destination cannot be deleted now: the destination
    is disabled or failing (``Remove from catalog``, once it is disabled, takes such copies
    out of the catalog)."""
    repo = await db.get(Repository, repository_id)
    destination = await db.get(Destination, repo.destination_id) if repo is not None else None
    if (
        destination is None
        or not destination.enabled
        or destination.status == DestinationStatus.DISABLED.value
    ):
        return "destination_disabled"
    if destination.status == DestinationStatus.FAILING.value:
        return "destination_failing"
    return None


def _space_message(pruned: st.StepResult) -> str | None:
    """Step message of the prune after an old-copies deletion. A repository to verify (a check
    found errors, or a copy was missing) is pruned only after a check passes, never by the next
    window straight away."""
    if pruned.outcome == "done":
        return None
    if pruned.reason == RepositoryStatus.CHECK_FAILED.value:
        return "old_copies_space_after_check"
    return "old_copies_space_later"


class MaintenanceError(Exception):
    """A request the runner refuses; ``code`` is stable, the message safe."""

    def __init__(self, message: str, *, code: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def op_status(result: st.StepResult) -> OperationStatus:
    if result.outcome in ("done", "passed"):
        return OperationStatus.SUCCEEDED
    if result.outcome in ("not_run", "skipped"):
        return OperationStatus.SKIPPED
    return OperationStatus.FAILED


@dataclass
class Job:
    kind: str
    """``forget``, ``prune``, ``check``, ``window`` (repository job), ``catalog`` (check of a
    catalog repository) or ``portainer`` (check of a Portainer instance's configuration
    backups)."""
    lane: str
    operation_id: UUID
    give_up_at: datetime
    repository_id: UUID | None = None
    destination_id: UUID | None = None
    portainer_id: UUID | None = None
    pass_id: UUID | None = None
    only: set[UUID] | None = None
    unknown_ids: set[str] | None = None
    read_all: bool = False
    force: bool = False
    children: dict[str, UUID] = field(default_factory=dict)
    not_before: datetime | None = None
    deferred: bool = False
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    finished: bool = False


class MaintenanceService:
    def __init__(self, runtime: Runtime, *, running_since: datetime | None = None) -> None:
        self.runtime = runtime
        self.running_since = running_since or utcnow()
        self._jobs: dict[str, list[Job]] = {"quick": [], "heavy": []}
        self._wake: dict[str, asyncio.Event] = {"quick": asyncio.Event(), "heavy": asyncio.Event()}
        self._stopping = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []
        self._catalog_locks: dict[str, asyncio.Lock] = {}
        self._late_at: datetime | None = None
        self._late_window: datetime | None = None
        self._last_purge: datetime | None = None
        self._first_tick = True
        self._checked: datetime | None = None
        """Up to where windows were looked at; stored only when a window was found (the
        setting is exported with the catalog: a value rewritten every tick would make every
        catalog copy differ)."""
        self._pass_lock = asyncio.Lock()

    # --- access ------------------------------------------------------------------------------

    @property
    def access(self) -> mr.ResticAccess:
        return self.runtime.maintenance_access or mr.DestinationAccess(self.runtime)

    def _catalog_lock(self, destination_id: UUID) -> asyncio.Lock:
        copier = self.runtime.catalog
        if copier is not None:
            return copier.target_lock(str(destination_id))
        return self._catalog_locks.setdefault(str(destination_id), asyncio.Lock())

    # --- lifecycle ---------------------------------------------------------------------------

    @property
    def tasks(self) -> tuple[asyncio.Task[Any], ...]:
        """The lanes and the ticker (the health check watches them)."""
        return tuple(self._tasks)

    async def start(self) -> None:
        async with self.runtime.session_factory() as db:
            parallel = await settings_store.get(db, ms.PARALLEL)
        self._tasks.append(asyncio.create_task(self._lane("quick")))
        for _ in range(parallel):
            self._tasks.append(asyncio.create_task(self._lane("heavy")))
        self._tasks.append(asyncio.create_task(self._ticker()))

    async def close(self) -> None:
        """The ticker and the idle lanes end at once; a lane running a job has
        :data:`loops.STOP_TIMEOUT` seconds to finish it, then it is cancelled (restic is
        killed; the next start finds the operation and ends it). Never cancelled inside a
        database read between jobs."""
        self._stopping.set()
        for wake in self._wake.values():
            wake.set()
        if self._tasks:
            _, late = await asyncio.wait(self._tasks, timeout=loops.STOP_TIMEOUT)
            for task in late:
                task.cancel()
            for task in late:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._tasks.clear()

    async def _ticker(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("maintenance tick failed")
            if await loops.pause(self._stopping, TICK):
                return

    async def _lane(self, lane: str) -> None:
        while not self._stopping.is_set():
            try:
                job = await self._take(lane)
            except Exception:
                log.exception("maintenance lane %s failed", lane)
                job = None
            if job is None:
                self._wake[lane].clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake[lane].wait(), 15)
                continue
            if self._stopping.is_set():
                self._jobs[lane].insert(0, job)  # not started: left as it was
                return
            try:
                await self._run(job)
            except Exception:
                log.exception("maintenance job %s failed", job.operation_id)
                await self._finish_unexpected(job)

    async def _take(self, lane: str) -> Job | None:
        now = utcnow()
        for job in list(self._jobs[lane]):
            if job.not_before is not None and job.not_before > now:
                continue
            of_a_pass = job.kind in ("window", "catalog", "portainer")
            if of_a_pass and await self.runtime.rounds_gate.busy():
                # Between jobs, no new window job starts while a round runs; a manual check or
                # prune queued behind it still may.
                continue
            self._jobs[lane].remove(job)
            return job
        return None

    def _queue(self, job: Job) -> None:
        self._jobs[job.lane].append(job)
        self._wake[job.lane].set()

    # --- operations --------------------------------------------------------------------------

    async def _new_op(
        self,
        db: AsyncSession,
        type_: str,
        *,
        requested_by: str,
        deadline: datetime,
        repository_id: UUID | None = None,
        stack_id: UUID | None = None,
        pass_id: UUID | None = None,
        parent_id: UUID | None = None,
        params: dict[str, Any] | None = None,
    ) -> Operation:
        op = Operation(
            type=type_,
            node_id=None,
            stack_id=stack_id,
            status=OperationStatus.PENDING.value,
            requested_by=requested_by,
            params=params or {},
            deadline_at=deadline,
            repository_id=repository_id,
            maintenance_pass_id=pass_id,
            parent_id=parent_id,
            created_at=utcnow(),
        )
        db.add(op)
        await db.flush()
        return op

    @staticmethod
    async def _start_op(db: AsyncSession, op_id: UUID, detail: str | None = None) -> None:
        await db.execute(
            update(Operation)
            .where(Operation.id == op_id)
            .values(status=OperationStatus.RUNNING.value, started_at=utcnow(), detail=detail)
        )

    @staticmethod
    async def _finish_op(
        db: AsyncSession,
        op_id: UUID,
        status: OperationStatus,
        *,
        reason: str | None = None,
        result: dict[str, Any] | None = None,
        detail: str | None = None,
    ) -> None:
        now = utcnow()
        op = await db.get(Operation, op_id)
        if op is None or op.status in FINAL_OPS:
            return
        op.status = status.value
        op.finished_at = now
        op.started_at = op.started_at or now
        op.failure_reason = reason if status != OperationStatus.SUCCEEDED else None
        if detail is not None:
            op.detail = detail[:512]
        if result is not None:
            op.result = result

    async def _repository_info(self, repository_id: UUID) -> tuple[UUID, UUID] | None:
        async with self.runtime.session_factory() as db:
            repo = await db.get(Repository, repository_id)
        return (repo.stack_id, repo.destination_id) if repo else None

    # --- requests ----------------------------------------------------------------------------

    async def held(self) -> bool:
        """True while the recovery hold lasts (stage 11)."""
        async with self.runtime.session_factory() as db:
            held = await self.runtime.recovery_hold.held(db)
            await db.commit()
        return held

    async def refuse_if_held(self, db: AsyncSession | None = None) -> None:
        """:class:`MaintenanceError` ``recovery_hold`` while forget and prune are suspended
        after a restore from the catalog. ``db``: read in the caller's transaction (the API
        asks before it spends a step-up code; on SQLite a second session would wait for the
        request's write lock)."""
        held = await self.runtime.recovery_hold.held(db) if db is not None else await self.held()
        if held:
            raise MaintenanceError(recovery_hold.MESSAGE, code=recovery_hold.REASON)

    async def request_forget(
        self,
        repository_id: UUID,
        requested_by: str,
        *,
        only: set[UUID] | None = None,
        unknown_ids: set[str] | None = None,
        reason: str = "apply",
    ) -> Job:
        await self.refuse_if_held()
        info = await self._repository_info(repository_id)
        if info is None:
            raise MaintenanceError("repository not found", code="not_found", status=404)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await self._new_op(
                db,
                TYPE_FORGET,
                requested_by=requested_by,
                deadline=now + QUICK_GIVE_UP,
                repository_id=repository_id,
                stack_id=info[0],
                params={
                    "trigger": reason,
                    "copies": sorted(str(c) for c in only) if only else None,
                    "snapshots": sorted(unknown_ids) if unknown_ids else None,
                },
            )
            await db.commit()
        job = Job(
            "forget",
            "quick",
            op.id,
            now + QUICK_GIVE_UP,
            repository_id=repository_id,
            only=only,
            unknown_ids=unknown_ids,
        )
        self._queue(job)
        return job

    async def request_old_copies(
        self,
        repository_id: UUID,
        requested_by: str,
        *,
        on_created: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> Job:
        """Delete the copies a destination change left on ``repository_id`` (owner decision of
        15 Dec): a ``forget`` operation (trigger ``old_copies``) that forgets every copy there
        and then prunes, under one hold of the repository. Never deferred: a busy repository
        when it runs fails it (``busy``), as the request was refused while busy. The caller
        checks that the repository is not the stack's current one; the forget step checks it
        again under the lock. ``on_created`` runs in the transaction that creates the
        operation (the API spends the step-up code there)."""
        await self.refuse_if_held()
        info = await self._repository_info(repository_id)
        if info is None:
            raise MaintenanceError("repository not found", code="not_found", status=404)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            try:
                op = await self._new_op(
                    db,
                    TYPE_FORGET,
                    requested_by=requested_by,
                    deadline=now + HEAVY_GIVE_UP,
                    repository_id=repository_id,
                    stack_id=info[0],
                    params={"trigger": OLD_COPIES, "destination_id": str(info[1])},
                )
                if on_created is not None:
                    await on_created(db)
                await db.commit()
            except IntegrityError:
                # The repository left the catalog meanwhile ("Remove from catalog" on its
                # destination): nothing is created and the step-up code stays unspent.
                await db.rollback()
                raise MaintenanceError(
                    "repository not found", code="not_found", status=404
                ) from None
        job = Job(OLD_COPIES, "heavy", op.id, now + HEAVY_GIVE_UP, repository_id=repository_id)
        self._queue(job)
        return job

    async def request_prune(self, repository_id: UUID, requested_by: str, *, force: bool) -> Job:
        await self.refuse_if_held()
        info = await self._repository_info(repository_id)
        if info is None:
            raise MaintenanceError("repository not found", code="not_found", status=404)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await self._new_op(
                db,
                TYPE_PRUNE,
                requested_by=requested_by,
                deadline=now + HEAVY_GIVE_UP,
                repository_id=repository_id,
                stack_id=info[0],
                params={"trigger": "manual", "force": force},
            )
            await db.commit()
        job = Job("prune", "heavy", op.id, now + HEAVY_GIVE_UP, repository_id=repository_id)
        job.force = force
        self._queue(job)
        return job

    async def request_check(self, repository_id: UUID, requested_by: str, *, read_all: bool) -> Job:
        await self.refuse_if_held()
        info = await self._repository_info(repository_id)
        if info is None:
            raise MaintenanceError("repository not found", code="not_found", status=404)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await self._new_op(
                db,
                TYPE_CHECK,
                requested_by=requested_by,
                deadline=now + HEAVY_GIVE_UP,
                repository_id=repository_id,
                stack_id=info[0],
                params={"trigger": "manual", "read_all": read_all},
            )
            await db.commit()
        job = Job("check", "heavy", op.id, now + HEAVY_GIVE_UP, repository_id=repository_id)
        job.read_all = read_all
        self._queue(job)
        return job

    async def after_round(self, stack_ids: Iterable[UUID]) -> None:
        """Stage 8 after-run hook (before the catalog copy): one forget for each repository of
        these stacks, in the quick lane. Returns when they have finished or been deferred, at
        most 10 minutes later."""
        async with self.runtime.session_factory() as db:
            repos = list(
                await db.scalars(
                    select(Repository.id).where(Repository.stack_id.in_(list(stack_ids)))
                )
            )
        jobs = []
        for repository_id in repos:
            queued = self._queued_forget(repository_id)
            if queued is not None:
                # One still waits (deferred while the repository is busy): it is the same work,
                # and what made it busy may have just ended.
                queued.not_before = None
                self._wake[queued.lane].set()
                jobs.append(queued)
                continue
            try:
                jobs.append(await self.request_forget(repository_id, audit.SYSTEM, reason="round"))
            except MaintenanceError:
                continue
        if not jobs:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*(j.settled.wait() for j in jobs)),
                AFTER_ROUND_WAIT.total_seconds(),
            )

    def _queued_forget(self, repository_id: UUID) -> Job | None:
        """A queued plain forget (not a delete by hand) of this repository, not yet running."""
        for job in self._jobs["quick"]:
            if (
                job.kind == "forget"
                and job.repository_id == repository_id
                and job.only is None
                and job.unknown_ids is None
                and not job.finished
            ):
                return job
        return None

    # --- running a job -----------------------------------------------------------------------

    async def _run(self, job: Job) -> None:
        now = utcnow()
        try:
            if await self.held():
                # Queued before the hold (or a job of a pass that started): deferred like a
                # busy repository, never run while the old central may still use the
                # repository (a check too: it may remove restic locks it finds).
                raise BusyError(recovery_hold.REASON)
            if job.kind in ("catalog", "portainer"):
                await self._run_central_check(job)
            else:
                await self._run_repository(job, now)
        except BusyError as err:
            if job.kind == OLD_COPIES:
                # Asked while the repository was free: a deletion is never deferred to a later
                # retry (it may still wait for a free heavy lane behind other maintenance).
                async with self.runtime.session_factory() as db:
                    await st.log_line(
                        db, job.operation_id, "error", f"repository in use ({err.reason})"
                    )
                    await self._finish_job(db, job, OperationStatus.FAILED, err.reason)
                    await db.commit()
                job.finished = True
                job.settled.set()
                return
            await self._defer(job, err.reason)
            return
        except mr.AccessError as err:
            async with self.runtime.session_factory() as db:
                await self._finish_job(db, job, OperationStatus.SKIPPED, err.code)
                await db.commit()
        job.finished = True
        job.settled.set()
        if job.pass_id is not None:
            await self._advance_passes(utcnow())

    async def _defer(self, job: Job, reason: str) -> None:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            give_up = job.give_up_at
            if job.pass_id is not None:
                pass_row = await db.get(MaintenancePass, job.pass_id)
                if pass_row is not None and pass_row.deadline_at is not None:
                    give_up = pass_row.deadline_at
            if now >= give_up:
                await self._finish_job(db, job, OperationStatus.SKIPPED, reason)
                await db.commit()
                job.finished = True
                job.settled.set()
                if job.pass_id is not None:
                    await self._advance_passes(now)
                return
            retry = BUSY_RETRY
            if job.lane == "quick":
                minutes = await settings_store.get(db, ms.FORGET_RETRY_MINUTES)
                retry = timedelta(minutes=minutes)
            line = (
                "suspended until an administrator confirms that the old central is off; retry later"
                if reason == recovery_hold.REASON
                else f"repository in use ({reason}); retry later"
            )
            await st.log_line(db, job.operation_id, "info", line)
            op = await db.get(Operation, job.operation_id)
            if op is not None:
                op.detail = f"waiting: {reason}"
            await db.commit()
        job.not_before = now + retry
        job.deferred = True
        job.settled.set()
        self._queue(job)

    async def _finish_job(
        self, db: AsyncSession, job: Job, status: OperationStatus, reason: str | None
    ) -> None:
        for child in job.children.values():
            await self._finish_op(db, child, OperationStatus.SKIPPED, reason=reason)
        await self._finish_op(db, job.operation_id, status, reason=reason)

    async def _finish_unexpected(self, job: Job) -> None:
        async with self.runtime.session_factory() as db:
            await self._finish_job(db, job, OperationStatus.FAILED, "internal_error")
            await db.commit()
        job.finished = True
        job.settled.set()

    @asynccontextmanager
    async def _held(self, job: Job) -> AsyncIterator[None]:
        assert job.repository_id is not None
        op_id = job.operation_id

        async def taken(db: AsyncSession) -> None:
            await self._start_op(db, op_id)

        async with hold(self.runtime, job.repository_id, op_id, on_taken=taken):
            yield

    async def _timeouts(self) -> tuple[float, float]:
        async with self.runtime.session_factory() as db:
            check_h = await settings_store.get(db, ms.CHECK_TIMEOUT_HOURS)
            prune_h = await settings_store.get(db, ms.PRUNE_TIMEOUT_HOURS)
        return check_h * 3600.0, prune_h * 3600.0

    async def _run_repository(self, job: Job, now: datetime) -> None:
        assert job.repository_id is not None
        ref = await forgets.target_ref(self.runtime, job.repository_id)
        if ref is None:
            async with self.runtime.session_factory() as db:
                await self._finish_job(db, job, OperationStatus.SKIPPED, "not_found")
                await db.commit()
            return
        check_timeout, prune_timeout = await self._timeouts()
        if job.kind == OLD_COPIES:
            # Checked again when the job starts: restic never runs against a destination that
            # was disabled or started failing since the request.
            async with self.runtime.session_factory() as db:
                problem = await old_copies_destination_problem(db, job.repository_id)
                if problem is not None:
                    await self._finish_job(db, job, OperationStatus.FAILED, problem)
                await db.commit()
            if problem is not None:
                return
        async with self.access.repository(job.repository_id) as cmd, self._held(job):
            if job.kind == "forget":
                result = await forgets.forget_repository(
                    self.runtime,
                    job.repository_id,
                    cmd,
                    now=utcnow(),
                    only=job.only,
                    unknown_ids=job.unknown_ids,
                    operation_id=job.operation_id,
                )
                await self._record(job.operation_id, result)
            elif job.kind == "prune":
                result = await prunes.prune_repository(
                    self.runtime,
                    ref,
                    cmd,
                    now=utcnow(),
                    timeout=prune_timeout,
                    force=job.force,
                    operation_id=job.operation_id,
                )
                await self._record(job.operation_id, result)
            elif job.kind == "check":
                result = await checks.check_target(
                    self.runtime,
                    ref,
                    cmd,
                    now=utcnow(),
                    read_all=job.read_all,
                    timeout=check_timeout,
                    operation_id=job.operation_id,
                )
                await self._record(job.operation_id, result)
            elif job.kind == OLD_COPIES:
                await self._old_copies_job(job, ref, cmd, prune_timeout)
            else:
                await self._window_job(job, ref, cmd, check_timeout, prune_timeout)

    async def _old_copies_job(
        self, job: Job, ref: TargetRef, cmd: mr.Command, prune_timeout: float
    ) -> None:
        """Steps ``forget`` (every copy of the repository) and ``prune``. A prune that is
        skipped or fails leaves the space to a later maintenance: a warning, the copies are
        gone all the same. On a repository to verify the prune waits for a check that passes
        (message ``old_copies_space_after_check``). A forget that stops halfway leaves its
        copies chosen for removal: they stay listed and a new request finishes them."""
        assert job.repository_id is not None
        op_id = job.operation_id
        async with self.runtime.session_factory() as db:
            await st.set_step(db, op_id, TYPE_FORGET, 1, StepState.RUNNING)
            await st.set_step(db, op_id, TYPE_PRUNE, 2, StepState.PENDING)
            await db.commit()
        forgot = await forgets.forget_repository(
            self.runtime, job.repository_id, cmd, now=utcnow(), operation_id=op_id, everything=True
        )
        forgot_ok = forgot.outcome == "done"
        pruned: st.StepResult | None = None
        refused = len(forgot.detail.get("refused") or {})
        removed = (
            int(forgot.detail.get("forgotten", 0))
            + int(forgot.detail.get("missing_cleared", 0))
            + int(forgot.detail.get("leftovers_cleared", 0))
        )
        # Step messages are codes the web translates (never restic text).
        message = f"old_copies_deleted:{removed}" if forgot_ok else None
        if forgot_ok and refused:
            message = f"{message}; old_copies_refused:{refused}"
        async with self.runtime.session_factory() as db:
            await st.set_step(
                db,
                op_id,
                TYPE_FORGET,
                1,
                StepState.DONE if forgot_ok else StepState.FAILED,
                message,
            )
            if forgot_ok:
                await st.set_step(db, op_id, TYPE_PRUNE, 2, StepState.RUNNING)
            else:
                await st.set_step(db, op_id, TYPE_PRUNE, 2, StepState.SKIPPED)
            await db.commit()
        if forgot_ok:
            pruned = await prunes.prune_repository(
                self.runtime, ref, cmd, now=utcnow(), timeout=prune_timeout, operation_id=op_id
            )
            async with self.runtime.session_factory() as db:
                await st.set_step(
                    db,
                    op_id,
                    TYPE_PRUNE,
                    2,
                    StepState.DONE if pruned.outcome == "done" else StepState.SKIPPED,
                    _space_message(pruned),
                )
                await db.commit()
        result: dict[str, Any] = {
            "trigger": OLD_COPIES,
            "outcome": forgot.outcome,
            "reason": forgot.reason,
            "forgotten": forgot.detail.get("forgotten", 0),
            "missing_cleared": forgot.detail.get("missing_cleared", 0),
            "refused": refused,
            "prune": pruned.outcome if pruned is not None else None,
        }
        warnings = int(refused > 0) + int(pruned is not None and pruned.outcome != "done")
        async with self.runtime.session_factory() as db:
            await self._finish_op(
                db,
                op_id,
                OperationStatus.SUCCEEDED if forgot_ok else OperationStatus.FAILED,
                reason=None if forgot_ok else (forgot.reason or "failed"),
                result=result,
            )
            op = await db.get(Operation, op_id)
            if op is not None and warnings:
                op.warnings = (op.warnings or 0) + warnings
            await db.commit()

    async def _window_job(
        self,
        job: Job,
        ref: TargetRef,
        cmd: mr.Command,
        check_timeout: float,
        prune_timeout: float,
    ) -> None:
        assert job.repository_id is not None
        results: dict[str, st.StepResult] = {}
        for name, position in CHILD_STEPS:
            child = job.children[name]
            async with self.runtime.session_factory() as db:
                await self._start_op(db, child)
                await st.set_step(db, job.operation_id, name, position, StepState.RUNNING)
                await db.commit()
            if name == TYPE_FORGET:
                result = await forgets.forget_repository(
                    self.runtime, job.repository_id, cmd, now=utcnow(), operation_id=child
                )
            elif name == TYPE_PRUNE:
                result = await prunes.prune_repository(
                    self.runtime, ref, cmd, now=utcnow(), timeout=prune_timeout, operation_id=child
                )
            else:
                result = await checks.check_target(
                    self.runtime, ref, cmd, now=utcnow(), timeout=check_timeout, operation_id=child
                )
            results[name] = result
            await self._record(child, result)
            async with self.runtime.session_factory() as db:
                await st.set_step(
                    db,
                    job.operation_id,
                    name,
                    position,
                    StepState.FAILED
                    if op_status(result) == OperationStatus.FAILED
                    else StepState.DONE,
                    None,  # the child operation carries the reason
                )
                await db.commit()
        failed = [n for n, r in results.items() if op_status(r) == OperationStatus.FAILED]
        status = OperationStatus.FAILED if failed else OperationStatus.SUCCEEDED
        async with self.runtime.session_factory() as db:
            await self._finish_op(
                db,
                job.operation_id,
                status,
                reason=(results[failed[0]].reason or "failed") if failed else None,
                result={n: {"outcome": r.outcome, "reason": r.reason} for n, r in results.items()},
            )
            await db.commit()

    async def _record(self, op_id: UUID, result: st.StepResult) -> None:
        async with self.runtime.session_factory() as db:
            await self._finish_op(
                db,
                op_id,
                op_status(result),
                reason=result.reason,
                result={"outcome": result.outcome, "reason": result.reason, **result.detail},
            )
            await db.commit()

    async def _run_central_check(self, job: Job) -> None:
        """The check of a repository only the central writes: a catalog or the configuration
        backups of a Portainer instance."""
        assert job.destination_id is not None
        if job.portainer_id is None:
            lock = self._catalog_lock(job.destination_id)
        else:
            assert self.runtime.portainer_backups is not None
            lock = self.runtime.portainer_backups.repository_lock(
                job.portainer_id, job.destination_id
            )
        if lock.locked():
            raise BusyError("busy")
        async with lock:
            async with self.runtime.session_factory() as db:
                destination = await db.get(Destination, job.destination_id)
                ref = TargetRef(
                    target=st.catalog_target(job.destination_id),
                    destination_id=job.destination_id,
                    destination_name=destination.name if destination else "",
                )
                access = self.access.catalog(job.destination_id)
                if job.portainer_id is not None:
                    ref = dataclasses.replace(
                        ref,
                        target=st.portainer_target(job.portainer_id, job.destination_id),
                        portainer_id=job.portainer_id,
                        portainer_name=await self._portainer_name(db, job.portainer_id),
                    )
                    access = self.access.portainer(job.portainer_id, job.destination_id)
                await self._start_op(db, job.operation_id)
                await db.commit()
            check_timeout, _prune = await self._timeouts()
            async with access as cmd:
                result = await checks.check_target(
                    self.runtime,
                    ref,
                    cmd,
                    now=utcnow(),
                    timeout=check_timeout,
                    operation_id=job.operation_id,
                )
            await self._record(job.operation_id, result)

    @staticmethod
    async def _portainer_name(db: AsyncSession, instance_id: UUID) -> str:
        """The instance's name, or the one its newest copy keeps once it was removed."""
        instance = await db.get(PortainerInstance, instance_id)
        if instance is not None:
            return instance.name
        name: str | None = await db.scalar(
            select(PortainerBackup.instance_name)
            .where(PortainerBackup.instance_id == instance_id)
            .order_by(PortainerBackup.created_at.desc())
            .limit(1)
        )
        return name or ""

    # --- window and passes -------------------------------------------------------------------

    async def window_times(self, db: AsyncSession) -> ScheduleTimes:
        window = await settings_store.get(db, ms.WINDOW)
        zone = await settings_store.get(db, settings_store.TIMEZONE)
        return ScheduleTimes.parse(window.at, [window.weekday], installation_time_zone=zone)

    async def next_window_at(self, now: datetime | None = None) -> datetime:
        async with self.runtime.session_factory() as db:
            times = await self.window_times(db)
        return next_run_after(times, now or utcnow())

    async def tick(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        async with self.runtime.session_factory() as db:
            times = await self.window_times(db)
            stored = await settings_store.get(db, ms.CHECKED_UNTIL)
            # The API sets the setting to "now" when the window changes: the later one wins.
            checked = max((c for c in (stored, self._checked) if c is not None), default=None)
            found = check_runs(times, checked, now, self.running_since)
            self._checked = now
            if stored is None or found.due or found.missed:
                await settings_store.set_value(db, ms.CHECKED_UNTIL, now)
                await db.commit()
        if self._first_tick and found.missed:
            newest = found.missed[-1]
            if now - newest < LATE_MAX_AGE:
                self._late_window = newest
                self._late_at = self.running_since + LATE_DELAY
        self._first_tick = False
        for window_at in found.due:
            await self.open_pass(PassTrigger.WINDOW, window_at)
        if self._late_at is not None and now >= self._late_at:
            self._late_at = None
            await self.open_pass(PassTrigger.LATE, self._late_window)
        await self._advance_passes(now)
        if self._last_purge is None or now - self._last_purge >= PURGE_EVERY:
            self._last_purge = now
            await self.purge(now)

    async def open_pass(
        self, trigger: PassTrigger, window_at: datetime | None, *, requested_by: str = audit.SYSTEM
    ) -> tuple[UUID, bool]:
        """A new pass, or the open one (a window that comes while a pass runs is merged into
        it). Returns its id and whether it is new."""
        async with self._pass_lock, self.runtime.session_factory() as db:
            current = await db.scalar(
                select(MaintenancePass).where(MaintenancePass.state.in_(OPEN_PASS)).limit(1)
            )
            if current is not None:
                if trigger != PassTrigger.MANUAL:
                    current.merged_windows += 1
                    await db.commit()
                return current.id, False
            row = MaintenancePass(
                trigger=trigger.value,
                window_at=window_at,
                state=PassState.WAITING_FOR_ROUNDS.value,
                total=0,
                done=0,
                deferred=0,
                failed=0,
                skipped=0,
                merged_windows=0,
                requested_by=requested_by,
                created_at=utcnow(),
            )
            db.add(row)
            await db.commit()
            log.info("maintenance pass %s opened (%s)", row.id, trigger.value)
            return row.id, True

    async def run_now(self, requested_by: str) -> UUID:
        await self.refuse_if_held()
        pass_id, new = await self.open_pass(PassTrigger.MANUAL, None, requested_by=requested_by)
        if not new:
            raise MaintenanceError("a maintenance pass is already running", code="pass_running")
        await self._advance_passes(utcnow())
        return pass_id

    async def _targets(self, db: AsyncSession) -> list[tuple[str, UUID, UUID | None]]:
        """(kind, id, other) of every repository on an enabled destination (other: its stack),
        every catalog repository written before and every Portainer instance with configuration
        backups (other: the destination); never checked first, then checked longest ago."""
        from ferryway_central.recovery.copier import CATALOG_STATE

        rows = list(
            await db.execute(
                select(Repository.id, Repository.stack_id, Repository.restic_id)
                .join(Destination, Destination.id == Repository.destination_id)
                .where(Destination.enabled.is_(True))
            )
        )
        states = {s.target: s for s in await db.scalars(select(RepositoryCheckState))}
        out: list[tuple[datetime | None, str, str, UUID, UUID | None]] = []
        for repository_id, stack_id, restic_id in rows:
            if restic_id is None:
                continue  # never initialised: nothing to maintain yet
            state = states.get(st.repository_target(repository_id))
            last = state.last_check_at if state else None
            out.append((last, str(repository_id), "repository", repository_id, stack_id))
        catalog = await settings_store.get(db, CATALOG_STATE)
        targets = catalog.get("targets") if isinstance(catalog, dict) else None
        enabled = {
            str(d) for d in await db.scalars(select(Destination.id).where(Destination.enabled))
        }
        for key, value in (targets or {}).items():
            written = isinstance(value, dict) and value.get("last_success_at")
            if key not in enabled or not written:
                continue
            destination_id = UUID(key)
            state = states.get(st.catalog_target(destination_id))
            last = state.last_check_at if state else None
            out.append((last, key, "catalog", destination_id, None))
        for instance_id, destination_id in await db.execute(
            select(PortainerBackup.instance_id, PortainerBackup.destination_id)
            .where(PortainerBackup.status.in_(STORED))
            .distinct()
        ):
            if str(destination_id) not in enabled:
                continue
            state = states.get(st.portainer_target(instance_id, destination_id))
            last = state.last_check_at if state else None
            out.append((last, str(instance_id), "portainer", instance_id, destination_id))
        out.sort(key=lambda t: (t[0] is not None, t[0] or datetime.min, t[1]))
        return [(kind, target_id, other) for _l, _k, kind, target_id, other in out]

    async def _advance_passes(self, now: datetime) -> None:
        async with self._pass_lock:
            # Asked before the session opens: the stage 8 gate reads the database in its own
            # session, which on SQLite would wait for this one's write transaction.
            rounds_busy = await self.runtime.rounds_gate.busy()
            async with self.runtime.session_factory() as db:
                await self._advance_pass(db, now, rounds_busy)

    async def _advance_pass(self, db: AsyncSession, now: datetime, rounds_busy: bool) -> None:
        row = await db.scalar(
            select(MaintenancePass).where(MaintenancePass.state.in_(OPEN_PASS)).limit(1)
        )
        if row is None:
            return
        if row.state == PassState.WAITING_FOR_ROUNDS.value:
            if rounds_busy:
                return
            if await self.runtime.recovery_hold.held(db):
                # After a restore from the catalog the pass (forget, prune and its checks)
                # waits for the confirmation that the old central is off.
                await db.commit()
                return
            jobs = await self._start_pass(db, row, now)
            await db.commit()
            # Only once their operations exist for everyone (a lane may start at once).
            for job in jobs:
                self._queue(job)
            return
        await self._maybe_end_pass(db, row, now)

    async def _start_pass(self, db: AsyncSession, row: MaintenancePass, now: datetime) -> list[Job]:
        """Create the pass's operations (caller commits) and return its jobs to queue."""
        hours = await settings_store.get(db, ms.PASS_DEADLINE_HOURS)
        row.state = PassState.RUNNING.value
        row.started_at = now
        row.deadline_at = now + timedelta(hours=hours)
        targets = await self._targets(db)
        row.total = len(targets)
        requested_by = row.requested_by or audit.SYSTEM
        jobs: list[Job] = []
        for kind, target_id, other_id in targets:
            if kind == "repository":
                stack_id = other_id
                parent = await self._new_op(
                    db,
                    TYPE_MAINTENANCE,
                    requested_by=requested_by,
                    deadline=row.deadline_at,
                    repository_id=target_id,
                    stack_id=stack_id,
                    pass_id=row.id,
                    params={"trigger": row.trigger},
                )
                job = Job(
                    "window",
                    "heavy",
                    parent.id,
                    row.deadline_at,
                    repository_id=target_id,
                    pass_id=row.id,
                )
                for name, position in CHILD_STEPS:
                    child = await self._new_op(
                        db,
                        name,
                        requested_by=requested_by,
                        deadline=row.deadline_at,
                        repository_id=target_id,
                        stack_id=stack_id,
                        pass_id=row.id,
                        parent_id=parent.id,
                    )
                    job.children[name] = child.id
                    await st.set_step(db, parent.id, name, position, StepState.PENDING)
            else:
                portainer_id = target_id if kind == "portainer" else None
                destination_id = other_id if other_id is not None else target_id
                target = (
                    st.catalog_target(destination_id)
                    if portainer_id is None
                    else st.portainer_target(portainer_id, destination_id)
                )
                op = await self._new_op(
                    db,
                    TYPE_CHECK,
                    requested_by=requested_by,
                    deadline=row.deadline_at,
                    pass_id=row.id,
                    params={"target": target},
                )
                job = Job(
                    kind,
                    "heavy",
                    op.id,
                    row.deadline_at,
                    destination_id=destination_id,
                    portainer_id=portainer_id,
                    pass_id=row.id,
                )
            jobs.append(job)
        log.info("maintenance pass %s started with %d jobs", row.id, row.total)
        return jobs

    async def _maybe_end_pass(self, db: AsyncSession, row: MaintenancePass, now: datetime) -> None:
        pending = [j for lane in self._jobs.values() for j in lane if j.pass_id == row.id]
        top = list(
            await db.execute(
                select(Operation.id, Operation.status).where(
                    Operation.maintenance_pass_id == row.id, Operation.parent_id.is_(None)
                )
            )
        )
        open_ops = [i for i, s in top if s in OPEN_OPS]
        running = [i for i, s in top if s == OperationStatus.RUNNING.value]
        deadline = row.deadline_at is not None and now >= row.deadline_at
        if open_ops and not (deadline and not running):
            if deadline:
                # No new job starts after the deadline; the running one finishes.
                for job in pending:
                    self._jobs[job.lane].remove(job)
                    await self._finish_job(db, job, OperationStatus.SKIPPED, "deadline")
                    job.finished = True
                    job.settled.set()
                await db.commit()
            return
        for job in pending:
            self._jobs[job.lane].remove(job)
            await self._finish_job(db, job, OperationStatus.SKIPPED, "deadline")
            job.finished = True
            job.settled.set()
        await db.flush()
        statuses = list(
            await db.scalars(
                select(Operation.status).where(
                    Operation.maintenance_pass_id == row.id, Operation.parent_id.is_(None)
                )
            )
        )
        row.done = sum(1 for s in statuses if s == OperationStatus.SUCCEEDED.value)
        row.failed = sum(1 for s in statuses if s == OperationStatus.FAILED.value)
        row.skipped = sum(1 for s in statuses if s == OperationStatus.SKIPPED.value)
        row.deferred = int(
            await db.scalar(
                select(func.count(func.distinct(OperationLog.operation_id)))
                .select_from(OperationLog)
                .join(Operation, Operation.id == OperationLog.operation_id)
                .where(
                    Operation.maintenance_pass_id == row.id,
                    Operation.parent_id.is_(None),
                    OperationLog.text.like("repository in use%"),
                )
            )
            or 0
        )
        row.state = PassState.INCOMPLETE.value if deadline and row.skipped else PassState.DONE.value
        row.finished_at = now
        await audit.record(
            db,
            action="maintenance.pass",
            target=f"maintenance_pass:{row.id}",
            detail={
                "trigger": row.trigger,
                "state": row.state,
                "total": row.total,
                "done": row.done,
                "failed": row.failed,
                "skipped": row.skipped,
                "deferred": row.deferred,
            },
        )
        destinations = list(
            await db.scalars(
                select(Repository.destination_id)
                .join(Operation, Operation.repository_id == Repository.id)
                .where(Operation.maintenance_pass_id == row.id)
                .distinct()
            )
        )
        await db.commit()
        log.info("maintenance pass %s ended: %s", row.id, row.state)
        if self.runtime.catalog is not None:
            self.runtime.catalog.notify_round_finished()
        supervisor = self.runtime.destinations
        if supervisor is not None:
            for destination_id in destinations:
                try:
                    await supervisor.refresh_space(destination_id)
                except Exception:  # an old value stays usable
                    log.warning("free space of destination %s not read again", destination_id)

    # --- startup and expiry ------------------------------------------------------------------

    async def recover(self) -> int:
        """Startup: maintenance operations left running become ``failed`` (``interrupted``),
        queued ones ``skipped``; their locks are freed and the next command on their
        repository first removes restic's lock; open passes become ``incomplete``."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            ops = list(
                await db.scalars(
                    select(Operation).where(
                        Operation.type.in_(CENTRAL_TYPES),
                        Operation.node_id.is_(None),
                        Operation.status.in_(OPEN_OPS),
                    )
                )
            )
            for op in ops:
                interrupted = op.status == OperationStatus.RUNNING.value
                op.status = (
                    OperationStatus.FAILED if interrupted else OperationStatus.SKIPPED
                ).value
                op.failure_reason = "interrupted" if interrupted else "central_restarted"
                op.finished_at = now
                op.started_at = op.started_at or now
                if interrupted and op.repository_id is not None:
                    info = await db.get(Repository, op.repository_id)
                    if info is not None:
                        state = await st.check_state(
                            db,
                            st.repository_target(op.repository_id),
                            destination_id=info.destination_id,
                            repository_id=op.repository_id,
                        )
                        state.unlock_needed = True
                elif (
                    interrupted
                    and op.params
                    and str(op.params.get("target", "")).startswith(
                        (st.CATALOG_PREFIX, st.PORTAINER_PREFIX)
                    )
                ):
                    target = str(op.params["target"])
                    row = await db.get(RepositoryCheckState, target)
                    if row is not None:
                        row.unlock_needed = True
            if ops:
                await db.execute(
                    delete(ResourceLock).where(ResourceLock.operation_id.in_([o.id for o in ops]))
                )
            await db.execute(
                update(OperationStep)
                .where(
                    OperationStep.operation_id.in_([o.id for o in ops] or [UUID(int=0)]),
                    OperationStep.state.in_((StepState.PENDING.value, StepState.RUNNING.value)),
                )
                .values(state=StepState.SKIPPED.value, finished_at=now)
            )
            await db.execute(
                update(MaintenancePass)
                .where(MaintenancePass.state.in_(OPEN_PASS))
                .values(state=PassState.INCOMPLETE.value, finished_at=now)
            )
            await db.commit()
        return len(ops)

    async def purge(self, now: datetime | None = None) -> dict[str, int]:
        """Forgotten copies, passes, maintenance operations and destination changes older
        than 180 days."""
        now = now or utcnow()
        cutoff = now - HISTORY
        async with self.runtime.session_factory() as db:
            copies = await db.execute(
                delete(BackupCopy).where(
                    BackupCopy.status == CopyStatus.FORGOTTEN.value,
                    BackupCopy.forgotten_at < cutoff,
                )
            )
            ops = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.type.in_(PURGED_TYPES),
                        Operation.node_id.is_(None),
                        Operation.status.in_(FINAL_OPS),
                        Operation.finished_at < cutoff,
                    )
                )
            )
            if ops:
                await db.execute(delete(OperationLog).where(OperationLog.operation_id.in_(ops)))
                await db.execute(delete(OperationStep).where(OperationStep.operation_id.in_(ops)))
                await db.execute(delete(Operation).where(Operation.id.in_(ops)))
            passes = await db.execute(
                delete(MaintenancePass).where(
                    MaintenancePass.state.not_in(OPEN_PASS), MaintenancePass.created_at < cutoff
                )
            )
            counts = {
                "copies": int(getattr(copies, "rowcount", 0) or 0),
                "operations": len(ops),
                "passes": int(getattr(passes, "rowcount", 0) or 0),
            }
            if any(counts.values()):
                await audit.record(db, action="maintenance.purge_history", detail=counts)
            await db.commit()
        return counts

    # --- helpers for the API -----------------------------------------------------------------

    def queued(self) -> list[Job]:
        return [j for lane in self._jobs.values() for j in lane]
