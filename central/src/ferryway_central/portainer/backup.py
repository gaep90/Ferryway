"""Backup of Portainer's configuration (docs/dev/phase2-portainer-design.md, Part 2).

Every instance has its configuration saved on a schedule: ``POST /api/backup`` with a password
derived from the master key, the encrypted archive spooled to a file and checked
(:mod:`ferryway_central.portainer.archive`), then written with restic to
``<root>/portainer/<instance-id>`` of every enabled primary destination. The central does it all,
like the catalog copy (:mod:`ferryway_central.recovery.copier`): no agent and no grant.

A run is an ``operations`` row of type :data:`TYPE_BACKUP` with no node. It is created ``pending``
when it is due or asked for, and starts when Portainer is free. A migration step or a restore on
another node that uses the instance is never made to wait for a backup after its first stop:

- the backup takes ``PortainerSync.write_lock``, opens the instance's ``BackupWindow`` and only
  then reads the database for such a run (:func:`used_by`); if there is one it lets go and stays
  ``pending``, tried again at the next tick;
- the migration step or restore commits its ``running`` state first and then waits for the window
  (:meth:`PortainerBackups.let_finish`), before it stops anything.

Whichever comes first, one of the two sees the other. The window covers Portainer's work only, not
the writing to the destinations.

Nothing starts while the central is held after a recovery: the old one may still write and prune
the same repositories."""

import asyncio
import contextlib
import hashlib
import logging
import os
import re
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from io import BufferedRandom
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts, audit, loops, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Node,
    Operation,
    OperationStatus,
    Outcome,
    PortainerInstance,
    Stack,
)
from ferryway_central.db.models_destinations import Destination, DestinationRole
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_portainer_backup import (
    STORED,
    PortainerBackup,
    PortainerBackupSettings,
    PortainerBackupStatus,
    PortainerBackupTrigger,
)
from ferryway_central.db.models_restore import Restore, RestoreMode, StackNodeHistory
from ferryway_central.maintenance.settings import RETENTION_DEFAULT, PolicyCounts
from ferryway_central.migration import model as mm
from ferryway_central.notify.service import installation_zone
from ferryway_central.portainer import archive
from ferryway_central.portainer.client import PortainerError
from ferryway_central.recovery import hold, locations
from ferryway_central.recovery.locations import DestinationAccess, LocationError
from ferryway_central.recovery.restic import (
    EXIT_LOCKED,
    EXIT_NO_REPOSITORY,
    EXIT_WRONG_PASSWORD,
    RepositoryLockedError,
    RepositoryNotFoundError,
    Restic,
    ResticError,
)
from ferryway_central.retention import CopyRecord, plan_retention
from ferryway_central.schedule.times import ScheduleTimes, next_run_after, runs_between

if TYPE_CHECKING:
    from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

TYPE_BACKUP = "portainer.backup"
HOST = "ferryway-central"
TAG = "ferryway-portainer"
FILENAME = "portainer-backup.tar.gz.encrypted"
SPOOL = "spool"

DEFAULT_AT = "04:00"
EVERY_DAY = list(range(7))
TICK = timedelta(seconds=30)
FIRST_RETRY = timedelta(minutes=15)
NEXT_RETRIES = timedelta(hours=1)
LOOK_BACK = timedelta(days=8)
"""A weekly schedule has a due time in it."""
HISTORY = timedelta(days=180)
PURGE_EVERY = timedelta(hours=1)
QUEUE_LIMIT = timedelta(days=1)
RESTIC_TIMEOUT = 6 * 3600.0

FAILURE_CODES = (
    "key_refused",
    "unreachable",
    "timeout",
    "certificate_changed",
    "archive_incomplete",
    "archive_unknown_format",
    "archive_too_large",
    "destination_unreachable",
    "repository_missing",
    "repository_locked",
    "master_key_wrong",
    "backup_failed",
)
PORTAINER_CODES = {
    "key_refused": "key_refused",
    "unreachable": "unreachable",
    "timeout": "timeout",
    "certificate_changed": "certificate_changed",
    # It was trusted when the instance was saved.
    "certificate_untrusted": "certificate_changed",
    "archive_too_large": "archive_too_large",
}
RESTIC_CODES = {
    EXIT_NO_REPOSITORY: "repository_missing",
    EXIT_LOCKED: "repository_locked",
    EXIT_WRONG_PASSWORD: "master_key_wrong",
    3: "backup_failed",
}

OPEN = (OperationStatus.PENDING.value, OperationStatus.RUNNING.value)
_VERSION = re.compile(r"[0-9A-Za-z.+-]{1,64}")


@dataclass(frozen=True)
class Limits:
    """Of the call to Portainer (tests make them small)."""

    size: int = 2 * 1024**3
    silence: timedelta = timedelta(minutes=10)
    """Portainer answers only when the deployments in progress have ended."""
    total: timedelta = timedelta(hours=1)
    gap: timedelta = timedelta(seconds=2)
    """Between two backups of one instance: Portainer names its work folder by the second."""
    again: timedelta = timedelta(seconds=5)
    """Before the second try after an archive without its database."""


class ClosingError(Exception):
    """The central stops: the next start makes up for the run."""


class PutOffError(Exception):
    """A migration step or a restore uses the instance now."""


class FailedError(Exception):
    """No archive from Portainer; ``code`` is one of :data:`FAILURE_CODES`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Archive:
    path: Path
    size: int
    sha256: str
    checked: bool
    version: str | None


@dataclass
class Retry:
    at: datetime
    attempt: int
    destinations: list[str]


@dataclass(frozen=True)
class Written:
    """What a run did on one destination."""

    destination_id: UUID
    name: str
    code: str | None
    snapshot_id: str | None = None


# --- settings ------------------------------------------------------------------------------------


async def times_of(db: AsyncSession, row: PortainerBackupSettings) -> ScheduleTimes:
    zone = await settings_store.get(db, settings_store.TIMEZONE)
    return ScheduleTimes.parse(row.at, row.weekdays, installation_time_zone=zone)


async def default_settings(db: AsyncSession, instance_id: UUID) -> PortainerBackupSettings:
    """The settings an instance gets (owner question 7), not added to the session."""
    keep = await settings_store.get(db, RETENTION_DEFAULT)
    row = PortainerBackupSettings(
        instance_id=instance_id,
        enabled=True,
        at=DEFAULT_AT,
        weekdays=list(EVERY_DAY),
        keep=keep.model_dump(),
        updated_at=utcnow(),
    )
    row.next_run_at = next_run_after(await times_of(db, row), utcnow())
    return row


async def ensure_settings(db: AsyncSession, instance_id: UUID) -> PortainerBackupSettings:
    """The instance's settings, created when missing (the caller commits)."""
    row = await db.get(PortainerBackupSettings, instance_id)
    if row is None:
        row = await default_settings(db, instance_id)
        db.add(row)
        await db.flush()
    return row


async def change_settings(
    db: AsyncSession,
    row: PortainerBackupSettings,
    *,
    enabled: bool,
    at: str,
    weekdays: Iterable[int],
    keep: PolicyCounts,
) -> None:
    """``ValueError`` for a time or days that are not valid (the caller commits)."""
    row.enabled = enabled
    row.at = at
    row.weekdays = sorted(set(weekdays))
    row.keep = keep.model_dump()
    row.updated_at = utcnow()
    times = await times_of(db, row)
    row.next_run_at = next_run_after(times, utcnow()) if enabled else None


async def instances_of(db: AsyncSession, run: StackMigration | Restore) -> set[UUID]:
    """The instances a migration or a restore uses: of its nodes, of the stack, and of the
    stack's record before a migration. The same rule as :func:`used_by`, from the other side."""
    if isinstance(run, StackMigration):
        nodes = [run.origin_node_id, run.target_node_id]
        found = {run.origin_portainer_instance_id}
    elif run.mode == RestoreMode.FULL_STACK.value:
        nodes = [n for n in (run.source_node_id, run.target_node_id) if n is not None]
        found = set()
    else:
        return set()
    found.update(await db.scalars(select(Node.portainer_instance_id).where(Node.id.in_(nodes))))
    found.add(await db.scalar(select(Stack.portainer_instance_id).where(Stack.id == run.stack_id)))
    return {i for i in found if i is not None}


async def used_by(db: AsyncSession, instance_id: UUID) -> bool:
    """Whether a migration step, or a restore on another node, that uses the instance runs."""
    nodes = select(Node.id).where(Node.portainer_instance_id == instance_id).scalar_subquery()
    migration = await db.scalar(
        select(Operation.id)
        .join(StackMigration, StackMigration.id == Operation.migration_id)
        .join(Stack, Stack.id == StackMigration.stack_id)
        .where(
            Operation.type.in_((mm.TYPE_PRECOPY, mm.TYPE_SWITCH, mm.TYPE_RETURN, mm.TYPE_CLEANUP)),
            Operation.status == OperationStatus.RUNNING.value,
            or_(
                StackMigration.origin_portainer_instance_id == instance_id,
                Stack.portainer_instance_id == instance_id,
                StackMigration.origin_node_id.in_(nodes),
                StackMigration.target_node_id.in_(nodes),
            ),
        )
        .limit(1)
    )
    if migration is not None:
        return True
    restore = await db.scalar(
        select(Operation.id)
        .join(Restore, Restore.operation_id == Operation.id)
        .join(Stack, Stack.id == Restore.stack_id)
        .where(
            Operation.status == OperationStatus.RUNNING.value,
            Restore.mode == RestoreMode.FULL_STACK.value,
            or_(
                Stack.portainer_instance_id == instance_id,
                Restore.source_node_id.in_(nodes),
                Restore.target_node_id.in_(nodes),
            ),
        )
        .limit(1)
    )
    return restore is not None


# --- copies --------------------------------------------------------------------------------------


async def moved_since(db: AsyncSession, instance_id: UUID) -> Callable[[datetime], list[str]]:
    """For the copies of the instance: the names of its stacks that were on another node when a
    copy was made. Such a stack must not be started from a Portainer restored from that copy: its
    data is where it moved to. A stack that came back since is where the copy says."""
    rows = await db.execute(
        select(
            StackNodeHistory.at,
            StackNodeHistory.from_node_id,
            Stack.id,
            Stack.name,
            Stack.node_id,
        )
        .join(Stack, Stack.id == StackNodeHistory.stack_id)
        .outerjoin(Operation, Operation.id == StackNodeHistory.operation_id)
        .outerjoin(StackMigration, StackMigration.id == Operation.migration_id)
        .outerjoin(Node, Node.id == StackNodeHistory.from_node_id)
        .where(
            Stack.deleted_at.is_(None),
            # A migration tells whose stack it was; for a restore (or a migration no longer
            # known) the node it left tells.
            case(
                (StackMigration.id.is_(None), Node.portainer_instance_id == instance_id),
                else_=StackMigration.origin_portainer_instance_id == instance_id,
            ),
        )
        .order_by(StackNodeHistory.at)
    )
    moves = [(at, origin, stack, name, now) for at, origin, stack, name, now in rows]

    def of(created_at: datetime) -> list[str]:
        first: dict[UUID, tuple[str, bool]] = {}
        for at, from_node, stack_id, name, now_on in moves:
            if at > created_at and stack_id not in first:
                first[stack_id] = (name, from_node != now_on)
        return sorted(name for name, away in first.values() if away)

    return of


async def stored(db: AsyncSession, instance_id: UUID, run_id: UUID) -> list[PortainerBackup]:
    """The copies of one run whose snapshots are still there, one per destination."""
    return list(
        await db.scalars(
            select(PortainerBackup)
            .where(
                PortainerBackup.instance_id == instance_id,
                PortainerBackup.run_id == run_id,
                PortainerBackup.status.in_(STORED),
            )
            .order_by(PortainerBackup.id)
        )
    )


def _restic_code(err: ResticError) -> str:
    return RESTIC_CODES.get(err.exit_code or -1, "destination_unreachable")


class PortainerBackups:
    """The backups of a running central (see the module docstring)."""

    def __init__(
        self, runtime: "Runtime", *, restic_binary: str | None = None, limits: Limits | None = None
    ) -> None:
        self.runtime = runtime
        self.limits = limits or Limits()
        self.binary = restic_binary
        self._accept = asyncio.Lock()
        self._repository_locks: dict[tuple[UUID, UUID], asyncio.Lock] = {}
        self._runs: dict[UUID, asyncio.Task[None]] = {}
        """The run of each instance, by instance."""
        self._last_call: dict[UUID, float] = {}
        self._retries: dict[UUID, Retry] = {}
        self._caught_up = False
        self._purged: datetime | None = None
        self._wake = asyncio.Event()
        self._ticking = asyncio.Lock()
        self._closing = asyncio.Event()

    # --- lifecycle ---------------------------------------------------------------------------

    @property
    def spool(self) -> Path:
        return self.runtime.settings.data_dir / SPOOL

    async def recover(self) -> int:
        """At start: the runs of the central that stopped are over, and their files go away. What
        they did not write is made up for at the first tick."""

        def sweep() -> None:
            self.spool.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.spool.chmod(0o700)
            for left in self.spool.iterdir():
                left.unlink(missing_ok=True)

        await asyncio.to_thread(sweep)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            ops = list(
                await db.scalars(
                    select(Operation).where(
                        Operation.type == TYPE_BACKUP, Operation.status.in_(OPEN)
                    )
                )
            )
            for op in ops:
                started = op.status == OperationStatus.RUNNING.value
                op.status = (OperationStatus.FAILED if started else OperationStatus.SKIPPED).value
                op.failure_reason = "interrupted" if started else "central_restarted"
                op.finished_at = now
            await db.commit()
        return len(ops)

    async def run(self) -> None:
        """Background task."""
        while not self._closing.is_set():
            self._wake.clear()  # before the tick: a request during it is not lost
            try:
                await self.tick()
            except Exception as err:  # the type only, as in _run_logged
                log.error(
                    "the Portainer backup schedule failed (%s); tried again shortly",
                    type(err).__name__,
                )
            if self._closing.is_set():
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK.total_seconds())

    def wake(self) -> None:
        self._wake.set()

    async def close(self) -> None:
        """A run that waits for Portainer or restic lets go at once (Portainer ends its backup by
        itself), and never inside a database transaction."""
        self._closing.set()
        self._wake.set()
        tasks = set(self._runs.values())
        if tasks:
            _, late = await asyncio.wait(tasks, timeout=loops.STOP_TIMEOUT)
            for task in late:
                task.cancel()
            for task in late:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _unless_closing[T](self, work: Coroutine[Any, Any, T]) -> T:
        """``work``, cancelled when the central stops (:class:`ClosingError`)."""
        task = asyncio.ensure_future(work)
        closing = asyncio.ensure_future(self._closing.wait())
        try:
            await asyncio.wait({task, closing}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                raise ClosingError
            return task.result()
        finally:
            for left in (task, closing):
                if not left.done():
                    left.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await left

    async def idle(self, timeout: float = loops.STOP_TIMEOUT) -> None:
        """Wait for the runs in progress (tests)."""
        if self._runs:
            await asyncio.wait(set(self._runs.values()), timeout=timeout)

    async def let_finish(self, run: StackMigration | Restore) -> None:
        """Wait until Portainer has ended the backups of the instances ``run`` uses. Called by a
        migration step or a restore that is already ``running`` and has stopped nothing yet."""
        if self.runtime.portainer is None:
            return
        async with read_session(self.runtime.session_factory) as db:
            instances = await instances_of(db, run)
        for instance_id in instances:
            await self.runtime.portainer.backup_window(instance_id).wait_idle()

    def repository_lock(self, instance_id: UUID, destination_id: UUID) -> asyncio.Lock:
        """Around everything that writes to, prunes or checks one repository."""
        return self._repository_locks.setdefault((instance_id, destination_id), asyncio.Lock())

    # --- schedule ----------------------------------------------------------------------------

    async def tick(self, now: datetime | None = None) -> None:
        async with self._ticking:
            await self._tick(now or utcnow())

    async def _tick(self, now: datetime) -> None:
        runtime = self.runtime
        if runtime.keys is None or not runtime.setup_completed:
            return
        async with read_session(runtime.session_factory) as db:
            if await runtime.recovery_hold.held(db):
                return
        await self._tidy(now)
        if not self._caught_up:
            await self._catch_up(now)
            self._caught_up = True
        await self._start_due(now)
        async with read_session(runtime.session_factory) as db:
            waiting = list(
                await db.scalars(
                    select(Operation)
                    .where(Operation.type == TYPE_BACKUP, Operation.status.in_(OPEN))
                    .order_by(Operation.created_at)
                )
            )
        for op in waiting:
            instance_id = UUID(str((op.params or {})["instance_id"]))
            if instance_id in self._runs or self._closing.is_set():
                continue
            if op.status == OperationStatus.RUNNING.value:
                await self._broken(op.id)
            else:
                task = asyncio.create_task(self._run_logged(op.id))
                self._runs[instance_id] = task
                task.add_done_callback(partial(self._ended, instance_id))

    def _ended(self, instance_id: UUID, _task: asyncio.Task[None]) -> None:
        self._runs.pop(instance_id, None)

    async def _tidy(self, now: datetime) -> None:
        """Settings for instances without any, alerts of what is gone, rows past their history.
        Nothing is written, and no write lock taken, when there is nothing to do."""
        async with read_session(self.runtime.session_factory) as db:
            missing = list(
                await db.scalars(
                    select(PortainerInstance.id).where(
                        PortainerInstance.id.not_in(select(PortainerBackupSettings.instance_id))
                    )
                )
            )
            watched = await db.scalars(
                select(PortainerBackupSettings.instance_id).where(PortainerBackupSettings.enabled)
            )
            destinations = await db.scalars(
                select(Destination.id).where(
                    Destination.enabled, Destination.role == DestinationRole.PRIMARY.value
                )
            )
            gone = await alerts.portainer_backups_unwatched(db, list(watched), list(destinations))
        purge = self._purged is None or now - self._purged >= PURGE_EVERY
        if not (missing or gone or purge):
            return
        async with self.runtime.session_factory() as db:
            for instance_id in missing:
                await ensure_settings(db, instance_id)
            for key in gone:
                await alerts.portainer_backup_gone(db, key)
            if purge:
                await self._purge(db, now)
            await db.commit()
        if purge:
            self._purged = now

    @staticmethod
    async def _purge(db: AsyncSession, now: datetime) -> None:
        await db.execute(
            delete(PortainerBackup).where(
                PortainerBackup.status == PortainerBackupStatus.FORGOTTEN.value,
                PortainerBackup.forgotten_at < now - HISTORY,
            )
        )
        await db.execute(
            delete(Operation).where(
                Operation.type == TYPE_BACKUP,
                Operation.status.not_in(OPEN),
                Operation.finished_at < now - HISTORY,
            )
        )

    async def _enabled(self, db: AsyncSession) -> list[PortainerBackupSettings]:
        return list(
            await db.scalars(select(PortainerBackupSettings).where(PortainerBackupSettings.enabled))
        )

    async def _catch_up(self, now: datetime) -> None:
        """A due time that passed while the central was off, or whose copy was lost with it, is
        made up for now: a backup of the configuration stops nothing."""
        late: list[tuple[UUID, list[str]]] = []
        async with self.runtime.session_factory() as db:
            assert self.runtime.keys is not None
            accesses = await locations.destinations(db, self.runtime.keys)
            targets = [str(a.destination_id) for a in accesses]
            for row in await self._enabled(db):
                times = await times_of(db, row)
                row.next_run_at = next_run_after(times, now)
                due = runs_between(times, now - LOOK_BACK, now)
                if not due or due[-1] <= row.updated_at:
                    continue
                written = {
                    str(d)
                    for d in await db.scalars(
                        select(PortainerBackup.destination_id).where(
                            PortainerBackup.instance_id == row.instance_id,
                            PortainerBackup.snapshot_id.is_not(None),
                            PortainerBackup.created_at >= due[-1],
                        )
                    )
                }
                if lacking := [t for t in targets if t not in written]:
                    late.append((row.instance_id, lacking))
            await db.commit()
        for instance_id, lacking in late:
            await self._request_quietly(instance_id, PortainerBackupTrigger.LATE, only=lacking)

    async def _start_due(self, now: datetime) -> None:
        async with read_session(self.runtime.session_factory) as db:
            rows = await self._enabled(db)
            enabled = {row.instance_id for row in rows}
            due = [
                row.instance_id
                for row in rows
                if row.next_run_at is not None and row.next_run_at <= now
            ]
        if due:
            async with self.runtime.session_factory() as db:
                for row in await self._enabled(db):
                    if row.instance_id in due:
                        row.next_run_at = next_run_after(await times_of(db, row), now)
                await db.commit()
        for instance_id in due:
            self._retries.pop(instance_id, None)
            await self._request_quietly(instance_id, PortainerBackupTrigger.SCHEDULE)
        for instance_id, retry in list(self._retries.items()):
            if instance_id not in enabled:
                del self._retries[instance_id]
            elif retry.at <= now:
                del self._retries[instance_id]
                await self._request_quietly(
                    instance_id,
                    PortainerBackupTrigger.SCHEDULE,
                    only=retry.destinations,
                    attempt=retry.attempt,
                )

    async def _request_quietly(
        self, instance_id: UUID, trigger: PortainerBackupTrigger, **options: Any
    ) -> None:
        """A run of the schedule: one already waiting or running takes its place."""
        try:
            await self.request(instance_id, trigger, **options)
        except PortainerError as err:
            log.info("Portainer backup (%s) not started: %s", trigger.value, err.code)

    async def request(
        self,
        instance_id: UUID,
        trigger: PortainerBackupTrigger,
        *,
        requested_by: str = audit.SYSTEM,
        only: list[str] | None = None,
        recreate: UUID | None = None,
        attempt: int = 0,
        accepted: Callable[[AsyncSession, Operation], Awaitable[None]] | None = None,
    ) -> UUID:
        """Queue a run; it starts at once unless Portainer is in use. ``only``: these destinations
        (a retry). ``recreate``: the destination whose vanished repository may be started again.
        ``accepted`` runs in the same transaction."""
        runtime = self.runtime
        async with self._accept, runtime.session_factory() as db:
            instance = await db.get(PortainerInstance, instance_id)
            if instance is None or runtime.keys is None:
                raise PortainerError("Portainer instance not found", code="not_found", status=404)
            if await runtime.recovery_hold.held(db):
                raise PortainerError(hold.MESSAGE, code="recovery_hold", status=409)
            if await open_run(db, instance_id) is not None:
                raise PortainerError(
                    "a backup of this instance is already waiting or running",
                    code="backup_running",
                    status=409,
                )
            if not await locations.destinations(db, runtime.keys):
                raise PortainerError(
                    "there is no enabled destination to write to",
                    code="no_destination",
                    status=409,
                )
            now = utcnow()
            op = Operation(
                type=TYPE_BACKUP,
                node_id=None,
                status=OperationStatus.PENDING.value,
                requested_by=requested_by,
                params={
                    "instance_id": str(instance_id),
                    "portainer": instance.name,
                    "trigger": trigger.value,
                    "only": only,
                    "recreate": str(recreate) if recreate else None,
                    "attempt": attempt,
                },
                deadline_at=now + QUEUE_LIMIT,
                created_at=now,
            )
            db.add(op)
            await db.flush()
            if accepted is not None:
                await accepted(db, op)
            op_id = op.id
            await db.commit()
        self.wake()
        return op_id

    # --- a run -------------------------------------------------------------------------------

    async def _run_logged(self, op_id: UUID) -> None:
        try:
            await self._run(op_id)
        except ClosingError:
            log.info("the Portainer backup %s stops with the central", op_id)
        except Exception as err:
            # The type only: a message could quote what Portainer or the database holds.
            log.error("the Portainer backup %s failed (%s)", op_id, type(err).__name__)
            try:
                await self._broken(op_id)
            except Exception as end:  # the next tick finds the operation without its task
                kind = type(end).__name__
                log.error("the end of the Portainer backup %s was not recorded (%s)", op_id, kind)

    async def _broken(self, op_id: UUID) -> None:
        """An error nobody expected ends like any failure: told, and tried again."""
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
            if op is None or op.status not in OPEN:
                return
            params = dict(op.params or {})
            assert self.runtime.keys is not None
            accesses = await locations.destinations(db, self.runtime.keys)
            instance_id = UUID(str(params["instance_id"]))
            written = {row.destination_id for row in await stored(db, instance_id, op_id)}
        only = params.get("only")
        outcomes = [
            Written(UUID(str(access.destination_id)), access.describe(), None)
            if UUID(str(access.destination_id)) in written
            else await self._record_failure(op_id, params, access, "backup_failed")
            for access in accesses
            if only is None or access.destination_id in only
        ]
        await self._conclude(op_id, params, "backup_failed", outcomes)

    async def _finish(
        self, op_id: UUID, status: OperationStatus, reason: str | None, result: dict[str, Any]
    ) -> None:
        async with self.runtime.session_factory() as db:
            await _close(db, op_id, status, reason, result)
            await db.commit()

    async def _run(self, op_id: UUID) -> None:
        runtime = self.runtime
        assert runtime.keys is not None
        async with read_session(runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
            if op is None or op.status != OperationStatus.PENDING.value:
                return
            params = dict(op.params or {})
            instance_id = UUID(str(params["instance_id"]))
            instance = await db.get(PortainerInstance, instance_id)
            settings = await db.get(PortainerBackupSettings, instance_id)
            accesses = await locations.destinations(db, runtime.keys)
        only = params.get("only")
        accesses = [a for a in accesses if only is None or a.destination_id in only]
        manual = params["trigger"] == PortainerBackupTrigger.MANUAL.value
        gone = instance is None or (not manual and (settings is None or not settings.enabled))
        if gone or not accesses:
            reason = "backup_disabled" if gone else "no_destination"
            await self._finish(op_id, OperationStatus.SKIPPED, reason, {})
            return
        with self._spooled(op_id) as path:
            try:
                made: Archive | str = await self._fetch(op_id, instance_id, path)
            except PutOffError:
                await self._put_off(op_id)
                return
            except FailedError as err:
                made = err.code
            outcomes = []
            for access in accesses:
                if isinstance(made, str):
                    outcome = await self._record_failure(op_id, params, access, made)
                else:
                    outcome = await self._write(op_id, params, access, made)
                outcomes.append(outcome)
        await self._conclude(op_id, params, made, outcomes)

    @contextlib.contextmanager
    def _spooled(self, name: UUID) -> Iterator[Path]:
        path = self.spool / f"{name}.archive"
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    async def _put_off(self, op_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(Operation.id == op_id)
                .values(
                    status=OperationStatus.PENDING.value,
                    started_at=None,
                    detail="waiting: a migration or a restore uses this Portainer",
                )
            )
            await db.commit()

    @asynccontextmanager
    async def _portainer(self, instance_id: UUID, op_id: UUID) -> AsyncIterator[None]:
        """Portainer for this backup alone (see the module docstring for the order)."""
        sync = self.runtime.portainer
        assert sync is not None
        async with sync.write_lock(instance_id):
            clock = asyncio.get_running_loop().time
            wait = self._last_call.get(instance_id, float("-inf")) - clock()
            await asyncio.sleep(max(0.0, wait + self.limits.gap.total_seconds()))
            with sync.backup_window(instance_id).open():
                async with self.runtime.session_factory() as db:
                    if await used_by(db, instance_id):
                        await db.commit()
                        raise PutOffError
                    await db.execute(
                        update(Operation)
                        .where(
                            Operation.id == op_id,
                            Operation.status == OperationStatus.PENDING.value,
                        )
                        .values(
                            status=OperationStatus.RUNNING.value, started_at=utcnow(), detail=None
                        )
                    )
                    await db.commit()
                try:
                    yield
                finally:
                    self._last_call[instance_id] = clock()

    async def _fetch(self, op_id: UUID, instance_id: UUID, path: Path) -> Archive:
        """The archive in ``path``, checked. An incomplete one is asked for a second time."""
        try:
            return await self._ask(op_id, instance_id, path)
        except FailedError as err:
            if err.code != "archive_incomplete":
                raise
        log.warning("Portainer answered an incomplete backup; asking again")
        await self._unless_closing(asyncio.sleep(self.limits.again.total_seconds()))
        return await self._ask(op_id, instance_id, path)

    async def _ask(self, op_id: UUID, instance_id: UUID, path: Path) -> Archive:
        runtime = self.runtime
        assert runtime.portainer is not None and runtime.keys is not None
        password = runtime.keys.portainer_backup_password(instance_id)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        try:
            async with read_session(runtime.session_factory) as db:
                access_version = await db.scalar(
                    select(PortainerInstance.version).where(PortainerInstance.id == instance_id)
                )
            access = await runtime.portainer.access(instance_id)
            async with runtime.portainer.client(access) as client:
                async with self._portainer(instance_id, op_id):
                    with os.fdopen(os.open(path, flags, 0o600), "wb") as to:
                        async with asyncio.timeout(self.limits.total.total_seconds()):
                            size, sha256 = await self._unless_closing(
                                client.download_backup(
                                    password, to, limit=self.limits.size, wait=self.limits.silence
                                )
                            )
                version = access_version
                with contextlib.suppress(PortainerError):
                    version = await client.version() or version
        except PortainerError as err:
            raise FailedError(PORTAINER_CODES.get(err.code, "backup_failed")) from None
        except TimeoutError:
            raise FailedError("timeout") from None
        try:
            await asyncio.to_thread(archive.check, path, password)
            checked = True
        except archive.ClearArchiveError as err:
            raise FailedError(err.code) from None
        except archive.ArchiveError as err:
            if err.code != "archive_unknown_format":
                raise FailedError(err.code) from None
            checked = False
        return Archive(path, size, sha256, checked, version)

    # --- the destinations --------------------------------------------------------------------

    async def read(self, instance_id: UUID, copies: list[PortainerBackup]) -> BufferedRandom:
        """The archive of ``copies`` (one run), as Portainer encrypted it, from the first
        destination that gives it whole: an open file already removed from the spool. An
        instance that was removed is no obstacle: only the ids matter."""
        assert self.runtime.keys is not None
        async with read_session(self.runtime.session_factory) as db:
            accesses = await locations.destinations(db, self.runtime.keys)
        by_id = {access.destination_id: access for access in accesses}
        for copy in copies:
            access = by_id.get(str(copy.destination_id))
            if access is None or copy.snapshot_id is None:
                continue
            with self._spooled(uuid4()) as path:
                file = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), "w+b")
            try:
                restic = self.restic(instance_id, access)
                await restic.dump_to(copy.snapshot_id, f"/{FILENAME}", file)
                if await asyncio.to_thread(_sha256, file) == copy.sha256:
                    return file
                log.warning("the Portainer backup read from %s is not the one kept", access.label)
            except (ResticError, LocationError) as err:
                log.warning("Portainer backup not read from %s: %s", access.label, err)
            except BaseException:
                file.close()
                raise
            file.close()
        raise PortainerError(
            "no destination gave the backup", code="destination_unreachable", status=502
        )

    def restic(self, instance_id: UUID, access: DestinationAccess) -> Restic:
        assert self.runtime.keys is not None
        return Restic(
            locations.portainer_location(access, str(instance_id)),
            self.runtime.keys.repository_password(instance_id),
            binary=self.binary,
            timeout=RESTIC_TIMEOUT,
        )

    async def _write(
        self, op_id: UUID, params: dict[str, Any], access: DestinationAccess, made: Archive
    ) -> Written:
        instance_id = UUID(str(params["instance_id"]))
        destination_id = UUID(str(access.destination_id))
        tags = [TAG, f"fw-instance={instance_id}", f"fw-run={op_id}"]
        if made.version and _VERSION.fullmatch(made.version):
            tags.append(f"fw-portainer={made.version}")
        async with self.repository_lock(instance_id, destination_id):
            async with read_session(self.runtime.session_factory) as db:
                before = await db.scalar(
                    select(PortainerBackup.id)
                    .where(
                        PortainerBackup.instance_id == instance_id,
                        PortainerBackup.destination_id == destination_id,
                        PortainerBackup.snapshot_id.is_not(None),
                    )
                    .limit(1)
                )
            # As for the catalog copy: a repository that held copies and disappeared (a folder
            # not mounted) is an error, not a fresh start, unless the administrator says so.
            create = before is None or params.get("recreate") == str(destination_id)
            try:
                restic = self.restic(instance_id, access)
                snapshot_id = await self._unless_closing(
                    self._store(restic, made.path, tags, create=create)
                )
            except (ResticError, LocationError) as err:
                log.warning("Portainer backup not written to %s: %s", access.describe(), err)
                code = (
                    _restic_code(err) if isinstance(err, ResticError) else "destination_unreachable"
                )
                return await self._record_failure(op_id, params, access, code)
            await self._record_copy(op_id, params, destination_id, made, snapshot_id)
            try:
                await self._clean_up(instance_id, destination_id, restic)
            except ResticError as err:  # the copy is there; the next run cleans up
                log.warning("old Portainer backups not removed from %s: %s", access.label, err)
        log.info("Portainer backup written to %s (snapshot %s)", access.label, snapshot_id[:8])
        return Written(destination_id, access.describe(), None, snapshot_id)

    async def _store(self, restic: Restic, path: Path, tags: list[str], *, create: bool) -> str:
        try:
            await restic.config()
        except RepositoryNotFoundError:
            if not create:
                raise
            await restic.init()
        except RepositoryLockedError:
            pass
        try:
            return await restic.backup_file(path, filename=FILENAME, host=HOST, tags=tags)
        except RepositoryLockedError:
            # Only this central writes here, one command at a time (``repository_lock``): the lock
            # was left by a command that was cut off.
            await restic.unlock_all()
            return await restic.backup_file(path, filename=FILENAME, host=HOST, tags=tags)

    async def _record_copy(
        self,
        op_id: UUID,
        params: dict[str, Any],
        destination_id: UUID,
        made: Archive,
        snapshot_id: str,
    ) -> None:
        instance_id = UUID(str(params["instance_id"]))
        status = PortainerBackupStatus.OK if made.checked else PortainerBackupStatus.UNCHECKED
        async with self.runtime.session_factory() as db:
            if await db.get(Destination, destination_id) is None:
                return
            await self._drop_failures(db, instance_id, destination_id)
            db.add(
                PortainerBackup(
                    instance_id=instance_id,
                    instance_name=str(params["portainer"]),
                    portainer_version=made.version,
                    destination_id=destination_id,
                    snapshot_id=snapshot_id,
                    size_bytes=made.size,
                    sha256=made.sha256,
                    run_id=op_id,
                    trigger=str(params["trigger"]),
                    status=status.value,
                )
            )
            await alerts.portainer_backup_written(db, instance_id, destination_id)
            await db.commit()

    @staticmethod
    async def _drop_failures(db: AsyncSession, instance_id: UUID, destination_id: UUID) -> None:
        """Only the last failure is kept: the operations tell the others."""
        await db.execute(
            delete(PortainerBackup).where(
                PortainerBackup.instance_id == instance_id,
                PortainerBackup.destination_id == destination_id,
                PortainerBackup.status == PortainerBackupStatus.FAILED.value,
            )
        )

    async def _record_failure(
        self, op_id: UUID, params: dict[str, Any], access: DestinationAccess, code: str
    ) -> Written:
        instance_id = UUID(str(params["instance_id"]))
        destination_id = UUID(str(access.destination_id))
        async with self.runtime.session_factory() as db:
            if await db.get(Destination, destination_id) is not None:
                before = await failure_of(db, instance_id, destination_id)
                await self._drop_failures(db, instance_id, destination_id)
                db.add(
                    PortainerBackup(
                        instance_id=instance_id,
                        instance_name=str(params["portainer"]),
                        destination_id=destination_id,
                        run_id=op_id,
                        trigger=str(params["trigger"]),
                        status=PortainerBackupStatus.FAILED.value,
                        failure_code=code,
                    )
                )
                if before != code:  # a lasting failure is audited once, not at every retry
                    await audit.record(
                        db,
                        action="portainer_backup.failed",
                        outcome=Outcome.FAILURE,
                        target=f"portainer:{instance_id}",
                        detail={"reason": code, "destination": str(destination_id)},
                    )
                await db.commit()
        return Written(destination_id, access.describe(), code)

    async def _clean_up(self, instance_id: UUID, destination_id: UUID, restic: Restic) -> None:
        """Retention on one repository: explicit snapshot ids, then prune."""
        async with read_session(self.runtime.session_factory) as db:
            settings = await db.get(PortainerBackupSettings, instance_id)
            zone = await installation_zone(db)
            rows = list(
                await db.scalars(
                    select(PortainerBackup).where(
                        PortainerBackup.instance_id == instance_id,
                        PortainerBackup.destination_id == destination_id,
                        PortainerBackup.status.in_(STORED),
                    )
                )
            )
        if settings is None:
            return  # the instance is gone: its copies stay
        plan = plan_retention(
            [
                CopyRecord(
                    id=str(row.id),
                    created_at=row.created_at,
                    complete=row.status == PortainerBackupStatus.OK.value,
                )
                for row in rows
            ],
            PolicyCounts.model_validate(settings.keep).policy(),
            now=utcnow(),
            tz=zone,
        )
        old = [row for row in rows if str(row.id) in plan.forget and row.snapshot_id]
        if not old:
            return
        # restic refuses the whole command when one id is missing (stage 9, check M1).
        present = {s.id for s in await self._unless_closing(restic.snapshots(TAG))}
        forget = [str(r.snapshot_id) for r in old if r.snapshot_id in present]
        await self._unless_closing(restic.forget(forget))
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(PortainerBackup)
                .where(PortainerBackup.id.in_([row.id for row in old]))
                .values(status=PortainerBackupStatus.FORGOTTEN.value, forgotten_at=utcnow())
            )
            await db.commit()
        await self._unless_closing(restic.prune())

    async def _conclude(
        self,
        op_id: UUID,
        params: dict[str, Any],
        made: Archive | str,
        outcomes: list[Written],
    ) -> None:
        """The operation's end, the alerts, and when to try the failed destinations again."""
        instance_id = UUID(str(params["instance_id"]))
        name = str(params["portainer"])
        failed = [o for o in outcomes if o.code is not None]
        general: str | None = made if isinstance(made, str) else None
        if isinstance(made, Archive) and not made.checked:
            general = "archive_unknown_format"
        now = utcnow()
        async with self.runtime.session_factory() as db:
            settings = await db.get(PortainerBackupSettings, instance_id)
            watched = settings is not None and settings.enabled
            if general is None:
                await alerts.portainer_backup_written(db, instance_id, None)
            elif watched:
                await alerts.portainer_backup_failed(
                    db, instance_id, name, general, operation_id=op_id
                )
            if isinstance(made, Archive) and watched:
                for outcome in failed:
                    assert outcome.code is not None
                    await alerts.portainer_backup_failed(
                        db,
                        instance_id,
                        name,
                        outcome.code,
                        destination_id=outcome.destination_id,
                        destination_name=outcome.name,
                        operation_id=op_id,
                    )
            reason = general or next((o.code for o in failed), None)
            result = {
                "size_bytes": made.size if isinstance(made, Archive) else None,
                "destinations": [
                    {"id": str(o.destination_id), "name": o.name, "reason": o.code}
                    for o in outcomes
                ],
            }
            if failed:
                await _close(db, op_id, OperationStatus.FAILED, reason, result)
            else:
                await _close(
                    db, op_id, OperationStatus.SUCCEEDED, None, result, 1 if general else 0
                )
            await db.commit()
        if len(failed) < len(outcomes) and self.runtime.catalog is not None:
            # A recovery then knows this copy: nothing else of the run asks for a catalog copy.
            self.runtime.catalog.notify_round_finished()
        self._retries.pop(instance_id, None)
        if failed and watched:
            attempt = int(params.get("attempt") or 0)
            wait = FIRST_RETRY if attempt == 0 else NEXT_RETRIES
            ids = [str(o.destination_id) for o in failed]
            self._retries[instance_id] = Retry(now + wait, attempt + 1, ids)


def _sha256(file: BufferedRandom) -> str:
    """Of the whole file, left at its beginning (blocking)."""
    file.seek(0)
    digest = hashlib.file_digest(file, "sha256").hexdigest()
    file.seek(0)
    return digest


async def _close(
    db: AsyncSession,
    op_id: UUID,
    status: OperationStatus,
    reason: str | None,
    result: dict[str, Any],
    warnings: int = 0,
) -> None:
    op = await db.get(Operation, op_id)
    if op is None or op.status not in OPEN:
        return
    now = utcnow()
    op.status = status.value
    op.failure_reason = reason
    op.started_at = op.started_at or now
    op.finished_at = now
    op.detail = None
    op.warnings = warnings or None
    op.result = result or None


async def open_run(db: AsyncSession, instance_id: UUID) -> Operation | None:
    """The run of the instance that waits or runs."""
    ops = await db.scalars(
        select(Operation).where(Operation.type == TYPE_BACKUP, Operation.status.in_(OPEN))
    )
    wanted = str(instance_id)
    return next((op for op in ops if (op.params or {}).get("instance_id") == wanted), None)


async def failure_of(db: AsyncSession, instance_id: UUID, destination_id: UUID) -> str | None:
    """Why the last run did not write to the destination; None when it did."""
    code: str | None = await db.scalar(
        select(PortainerBackup.failure_code)
        .where(
            PortainerBackup.instance_id == instance_id,
            PortainerBackup.destination_id == destination_id,
            PortainerBackup.status == PortainerBackupStatus.FAILED.value,
        )
        .order_by(PortainerBackup.created_at.desc())
        .limit(1)
    )
    return code


async def last_success(
    db: AsyncSession, instance_id: UUID, destination_id: UUID
) -> datetime | None:
    found: datetime | None = await db.scalar(
        select(func.max(PortainerBackup.created_at)).where(
            PortainerBackup.instance_id == instance_id,
            PortainerBackup.destination_id == destination_id,
            PortainerBackup.snapshot_id.is_not(None),
        )
    )
    return found
