"""Backup operations on the central (stage 6 design, "Operation lifecycle", "Locks",
"Steps", "Central contract"; specification "Backup", "Canale agente-centrale",
"Pianificazione").

Life of a backup (stored states; ``pending`` is the specification's "waiting"):

1. ``request`` queues it (``pending``; at most one open backup per stack; refused while the
   stack has one with an unknown outcome: the central never creates a replacement).
2. One dispatch loop per node (:meth:`BackupService.kick`) starts the oldest queued backup
   when the node is connected, has sent its ``Resync`` on this connection and holds no long
   operation. It re-checks stack, node and round, takes the node lock (exclusive) and the
   repository lock (shared) together, and runs the central preparation with the stack
   running: inventory refresh, definition read, repository open or created, free space,
   include list, parent snapshot. Any failure: ``failed``, stack untouched.
3. Just before the frame leaves, in one transaction: the re-checks again, the data grant
   (stage 5 interface) and ``sent`` with the delivery deadline (now + 5 min). The repository
   password is derived from the master key for the frame only and never stored.
4. ``OperationAccepted`` -> ``running``; ``Progress`` (kept in memory), ``BackupStepEvent``
   (step rows), ``LogLines`` (stored, then ``LogAck``) while it runs.
5. ``OperationResult`` (or a ``Resync`` entry carrying it) -> the final state; then
   ``BackupResultAck``. A result is applied once and acknowledged every time. When it carries
   a snapshot, the copy row is written and the metadata snapshot follows (the repository
   lock is kept until that attempt ends); the node lock is released at once.
6. Channel closed, no frame for 90 s or central restart while ``sent``/``running``:
   ``unknown``, locks and grant kept, alert hook after one hour. The node's next ``Resync``
   closes it with the real outcome. An operation that was never accepted and is absent from
   the ``Resync`` was never journaled by the agent: it returns to the queue and is sent
   again with the same id (the agent executes an id at most once).

The stale restic lock of the specification's error table (``preflight_locked``) is removed
with ``unlock --remove-all`` only when nothing else holds or uses the repository, then one
retry operation is queued (``retry_of``); a retry is never retried.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.backup import grants, locks, metadata
from ferryway_central.backup import model as m
from ferryway_central.backup.alerting import OperationRef
from ferryway_central.backup.storage import MIN_FREE_BYTES, RepositoryRef, StorageError
from ferryway_central.channel import contain
from ferryway_central.channel.protocol import clean_text
from ferryway_central.channel.registry import Connection, ConnectionClosedError
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Component,
    ComponentKind,
    Node,
    NodeInventory,
    NodeStatus,
    Operation,
    OperationStatus,
    Stack,
    StackStatus,
)
from ferryway_central.db.models_destinations import GrantEndReason, Repository
from ferryway_central.db.models_operations import (
    LIVE_COPY_STATES,
    BackupCopy,
    CopyKind,
    CopyStatus,
    LockMode,
    LockResource,
    OperationLog,
    OperationStep,
    ResourceLock,
    StepState,
)
from ferryway_central.definitions import bundle as bundles
from ferryway_central.destinations.locks import LOCKS, RepositoryBusyError
from ferryway_central.inventory import system_paths
from ferryway_central.maintenance import unknown as unknown_snapshots
from ferryway_central.migration import copies as migration_copies
from ferryway_central.migration.model import TYPE_COPY, TYPE_IMAGE_EXPORT
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.recovery import hold
from ferryway_central.restic import ResticError
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

log = logging.getLogger(__name__)

SYSTEM = audit.SYSTEM
ORPHAN_ADOPTED = "adopted"
ORPHAN_PENDING = "pending"
ORPHAN_UNKNOWN = "unknown"
ORPHAN_HOT = "hot"
_LEVELS = {
    pb.LOG_LEVEL_DEBUG: "debug",
    pb.LOG_LEVEL_INFO: "info",
    pb.LOG_LEVEL_WARN: "warn",
    pb.LOG_LEVEL_ERROR: "error",
}


class BackupRefusedError(StackError):
    """A request that cannot be accepted; ``code`` and ``status`` for the API (a
    :class:`StackError`, so the API's domain error handler answers it)."""

    def __init__(
        self, message: str, *, code: str, status: int = 409, operation_id: UUID | None = None
    ) -> None:
        super().__init__(message, status=status, code=code)
        self.operation_id = operation_id


class PrepareFailedError(Exception):
    """``subject`` (a component key) is added to the step message code: ``<code>:<subject>``."""

    def __init__(self, message: str, *, code: str, subject: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.subject = subject


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def _uuid(text: str) -> UUID | None:
    try:
        return UUID(text)
    except ValueError:
        return None


def included_data(comps: list[Component]) -> tuple[list[str], list[str]]:
    """The volumes and bind folders a backup copies: present and included, sorted. Both empty:
    the copy holds the definition only (owner decision of 11 Dec)."""
    volumes = sorted(
        c.key for c in comps if c.kind == ComponentKind.VOLUME.value and c.included and c.present
    )
    binds = sorted(
        c.key for c in comps if c.kind == ComponentKind.BIND.value and c.included and c.present
    )
    return volumes, binds


def _holds_docker_data(path: str, docker_root: str | None) -> bool:
    """``path`` contains the data directory of Docker (the agent's rule). containerd's data
    directory is an ordinary folder here (owner decision of 11 Dec)."""
    cleaned = system_paths.clean(path)
    root = system_paths.clean(docker_root) if docker_root else system_paths.DEFAULT_DOCKER_ROOT
    return cleaned == "/" or root == cleaned or root.startswith(cleaned.rstrip("/") + "/")


def _unsafe_component(comps: list[Component], docker_root: str | None) -> str | None:
    """The message for the first included bind folder or bind-backed volume that the agent
    refuses (stage 6 agent items 18 and 19): a system path, or a folder that contains the data
    of Docker. The backup fails in preparation instead of on every run."""
    found = _unsafe_component_of(comps, docker_root)
    return found[0] if found is not None else None


def _unsafe_component_of(comps: list[Component], docker_root: str | None) -> tuple[str, str] | None:
    """:func:`_unsafe_component` with the component's key: ``(message, key)``."""
    for c in sorted(comps, key=lambda x: (x.kind, x.key)):
        if not c.included:
            continue
        device = str((c.summary or {}).get("bind_device") or "")
        if c.kind == ComponentKind.BIND.value:
            path, what = c.key, f"the bind folder {c.key}"
        elif c.kind == ComponentKind.VOLUME.value and device:
            path = device
            what = f"the volume {c.key} (folder {path})"
        else:
            continue
        if not path.startswith("/"):
            continue
        if system_paths.system_reason(path, docker_root) is not None:
            return (
                f"{what} is a system path; exclude it from the backup in the stack settings",
                c.key,
            )
        if _holds_docker_data(path, docker_root):
            return (
                f"{what} contains the data of Docker; exclude it from the backup in the stack "
                "settings",
                c.key,
            )
    return None


def _destination_of(op: Operation) -> UUID | None:
    """Where a schedule sends this copy; None: the stack's own destination."""
    value = (op.params or {}).get("destination_id")
    return UUID(value) if value else None


class BackupService:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.progress: dict[UUID, dict[str, Any]] = {}
        """Latest ``Progress`` per running operation (not stored)."""
        self._tasks: set[asyncio.Task[Any]] = set()
        self._pumps: dict[UUID, asyncio.Lock] = {}
        self._again: set[UUID] = set()
        self._resynced: dict[UUID, UUID] = {}
        """Node id -> id of the connection whose ``Resync`` has been processed."""
        self._log_last: dict[UUID, int] = {}
        self._last_meta_retry: datetime | None = None
        self._last_purge: datetime | None = None
        self._backup_ids: set[UUID] = set()
        self._meta_busy: set[UUID] = set()
        """Copies whose metadata snapshot is being written (one writer per copy)."""
        self._meta_holds: set[UUID] = set()
        """Final operations whose repository lock is kept until their first metadata attempt
        ends."""
        self._unlock_holds: set[UUID] = set()
        """Final operations holding the repository lock exclusively for ``unlock``."""
        self._closing = False
        """Set by :meth:`close`: nothing new starts (see :meth:`spawn`)."""

    # --- tasks ------------------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        if self._closing:
            # The central is stopping. The sweep loop runs until the lifespan cancels it, after
            # this service is closed: a task it started now would still be using the database
            # when the engine is disposed, and its connection would go back to the disposed
            # pool, never closed. The next start resumes the work (recover, first sweep).
            coro.close()
            return asyncio.ensure_future(asyncio.sleep(0))

        async def guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("backup task failed")

        wrapped = guard()
        task = asyncio.ensure_future(wrapped)
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                wrapped.close()
                coro.close()

        task.add_done_callback(done)
        return task

    async def idle(self, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._tasks and loop.time() < deadline:
            await asyncio.wait(set(self._tasks), timeout=0.05)

    async def close(self) -> None:
        self._closing = True
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def run(self, every: timedelta = timedelta(seconds=5)) -> None:
        while True:
            await asyncio.sleep(every.total_seconds())
            try:
                await self.sweep()
            except Exception:
                log.exception("backup sweep failed")

    # --- helpers ----------------------------------------------------------------------------

    async def owns(self, op_id: UUID) -> bool:
        """True when ``op_id`` is a backup operation (frames are routed here)."""
        if op_id in self._backup_ids:
            return True
        # Asked for every frame of an agent: a read that never queues at SQLite's write gate.
        async with read_session(self.runtime.session_factory) as db:
            type_ = await db.scalar(select(Operation.type).where(Operation.id == op_id))
        if type_ == m.TYPE_BACKUP:
            self._backup_ids.add(op_id)
            return True
        return False

    async def _ref(self, db: AsyncSession, op: Operation) -> OperationRef:
        stack = await db.get(Stack, op.stack_id) if op.stack_id else None
        node = await db.get(Node, op.node_id)
        return OperationRef(
            operation_id=op.id,
            stack_id=op.stack_id,
            stack_name=stack.name if stack else None,
            node_id=op.node_id,
            node_name=node.name if node else None,
        )

    async def _set_step(
        self,
        db: AsyncSession,
        op_id: UUID,
        name: str,
        state: StepState,
        message: str | None = None,
        at: datetime | None = None,
    ) -> None:
        step = await db.scalar(
            select(OperationStep).where(
                OperationStep.operation_id == op_id, OperationStep.name == name
            )
        )
        if step is None:
            return
        at = at or utcnow()
        if state == StepState.RUNNING:
            if step.state in (StepState.DONE.value, StepState.FAILED.value):
                return
            step.started_at = step.started_at or at
        elif state != StepState.PENDING:
            step.started_at = step.started_at or at
            step.finished_at = at
        step.state = state.value
        if message is not None:
            step.message = clean_text(message, 512) or None

    async def _close_steps(self, db: AsyncSession, op_id: UUID, *, failed_running: bool) -> None:
        """Steps still running become failed (or done), pending agent steps skipped."""
        now = utcnow()
        for step in await db.scalars(
            select(OperationStep).where(OperationStep.operation_id == op_id)
        ):
            if step.state == StepState.RUNNING.value:
                step.state = (StepState.FAILED if failed_running else StepState.DONE).value
                step.finished_at = now
            elif step.state == StepState.PENDING.value and step.name in m.AGENT_STEPS:
                step.state = StepState.SKIPPED.value

    def _conn(self, node_id: UUID) -> Connection | None:
        return self.runtime.channels.get(node_id)

    def _ready_conn(self, node_id: UUID) -> Connection | None:
        """The node's connection once its ``Resync`` has been processed (never before: an
        operation sent earlier could be requeued by that ``Resync`` while the agent runs it)."""
        conn = self._conn(node_id)
        if conn is None or self._resynced.get(node_id) != conn.id:
            return None
        return conn

    async def _release_final_locks(self, db: AsyncSession) -> int:
        """Free the locks still held by final operations (an interrupted release, a race
        with a cancel), except those kept on purpose by this process."""
        rows = list(
            await db.execute(
                select(ResourceLock.id, ResourceLock.operation_id)
                .join(Operation, Operation.id == ResourceLock.operation_id)
                .where(Operation.status.in_(m.FINAL))
            )
        )
        kept = self._meta_holds | self._unlock_holds
        ids = [lock_id for lock_id, op_id in rows if op_id not in kept]
        if ids:
            await db.execute(delete(ResourceLock).where(ResourceLock.id.in_(ids)))
            log.info("freed %d lock(s) left by finished operations", len(ids))
        return len(ids)

    def _revive(self, op: Operation, now: datetime) -> bool:
        """A frame about the operation proves the agent runs it: ``sent``/``unknown`` become
        ``running`` (``OperationAccepted`` may have gone out on a connection that closed).
        Returns True when a cancel request waits to be sent."""
        if op.status not in (OperationStatus.SENT.value, OperationStatus.UNKNOWN.value):
            return False
        was_unknown = op.status == OperationStatus.UNKNOWN.value
        op.status = OperationStatus.RUNNING.value
        op.started_at = op.started_at or now
        op.unknown_since = None
        op.unknown_alerted_at = None  # a new unknown period alerts again
        return was_unknown and op.cancel_requested_at is not None

    # --- requests (API) ---------------------------------------------------------------------

    async def request(
        self,
        stack_id: UUID,
        requested_by: str,
        *,
        kind: CopyKind = CopyKind.MANUAL,
        schedule_id: UUID | None = None,
        retry_of: UUID | None = None,
        queue_deadline: timedelta | None = None,
        parent_id: UUID | None = None,
        restore_id: UUID | None = None,
        migration_id: UUID | None = None,
        destination_id: UUID | None = None,
    ) -> tuple[UUID, bool]:
        """Queue a backup of the stack; returns (operation id, queued behind other work).
        ``queue_deadline``: longest wait in the queue (default 12 h; a round passes its own).
        ``parent_id``: the safety copy of a restore (stage 10), run under its parent's locks;
        any other backup is refused while a restore of the stack is open. ``destination_id``: where
        a schedule sends the copy, instead of the stack's own destination."""
        now = utcnow()
        queue_until = now + (queue_deadline or m.QUEUE_DEADLINE)
        async with self.runtime.session_factory() as db:
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.deleted_at is not None:
                raise BackupRefusedError("stack not found", code="not_found", status=404)
            if stack.status != StackStatus.PRESENT.value:
                raise BackupRefusedError(
                    "the stack is missing from its node; refresh the inventory",
                    code="stack_missing",
                )
            node = await db.get(Node, stack.node_id)
            if node is None or node.deleted_at is not None:
                raise BackupRefusedError("node not found", code="not_found", status=404)
            if node.status != NodeStatus.ACTIVE.value:
                raise BackupRefusedError("the node is revoked", code="node_revoked")
            # After a restore from the catalog nothing is stopped until an administrator
            # confirms that the old central is off; a restore's safety copy runs under the
            # restore's locks (stage 11, Resolved 22).
            if parent_id is None and await self.runtime.recovery_hold.held(db):
                raise BackupRefusedError(hold.MESSAGE, code=hold.REASON)
            if parent_id is None and await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == stack_id,
                    Operation.type == "restore",
                    Operation.status.in_(m.ACTIVE),
                )
            ):
                raise BackupRefusedError(
                    "a restore of this stack is in progress", code="restore_in_progress"
                )
            if parent_id is None and await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == stack_id,
                    Operation.type.in_(
                        (
                            "migration.precopy",
                            "migration.switch",
                            "migration.return",
                            "migration.cleanup",
                        )
                    ),
                    Operation.status.in_(m.ACTIVE),
                )
            ):
                # Phase 2: a migration step of the stack runs (its locks hold the node).
                raise BackupRefusedError(
                    "a migration step of this stack is in progress", code="migration_in_progress"
                )
            existing = await db.scalar(
                select(Operation)
                .where(
                    Operation.stack_id == stack_id,
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status.in_(m.ACTIVE),
                )
                .order_by(Operation.created_at)
                .limit(1)
            )
            if existing is not None:
                if existing.status == OperationStatus.UNKNOWN.value:
                    raise BackupRefusedError(
                        "the outcome of the previous backup of this stack is unknown; wait "
                        "for the node to report it, or close it as failed on the Activity page",
                        code="outcome_unknown",
                        operation_id=existing.id,
                    )
                raise BackupRefusedError(
                    "a backup of this stack is already queued or running",
                    code="backup_already_queued",
                    operation_id=existing.id,
                )
            op = Operation(
                type=m.TYPE_BACKUP,
                node_id=stack.node_id,
                stack_id=stack.id,
                status=OperationStatus.PENDING.value,
                requested_by=requested_by,
                params={
                    "queue_deadline": queue_until.isoformat(),
                    **({"destination_id": str(destination_id)} if destination_id else {}),
                },
                deadline_at=queue_until,
                created_at=now,
                copy_kind=kind.value,
                schedule_id=schedule_id,
                retry_of=retry_of,
                parent_id=parent_id,
                restore_id=restore_id,
                migration_id=migration_id,
            )
            db.add(op)
            try:
                await db.flush()
            except IntegrityError:
                # A concurrent request won (unique index on the open backup of a stack).
                raise BackupRefusedError(
                    "a backup of this stack is already queued or running",
                    code="backup_already_queued",
                ) from None
            for position, name in enumerate(m.STEPS):
                db.add(OperationStep(operation_id=op.id, name=name, position=position))
            busy = bool(await locks.holders(db, LockResource.NODE, stack.node_id))
            ahead = await db.scalar(
                select(func.count())
                .select_from(Operation)
                .where(
                    Operation.node_id == stack.node_id,
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status.in_(m.ACTIVE),
                    Operation.id != op.id,
                )
            )
            node_id, op_id = stack.node_id, op.id
            await db.commit()
        self._backup_ids.add(op_id)
        self.kick(node_id)
        return op_id, busy or bool(ahead) or self._conn(node_id) is None

    async def cancel(self, op_id: UUID) -> str:
        """Cancel a backup; returns its state after the request (``cancelled`` at once when
        it was only queued, otherwise unchanged until the agent reports)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            # Row lock (PostgreSQL): a dispatch that is claiming the operation finishes first,
            # so its locks are visible below.
            op = await db.scalar(select(Operation).where(Operation.id == op_id).with_for_update())
            if op is None or op.type != m.TYPE_BACKUP:
                raise BackupRefusedError("operation not found", code="not_found", status=404)
            if op.status in m.FINAL:
                raise BackupRefusedError("the operation has already ended", code="finished")
            op.cancel_requested_at = op.cancel_requested_at or now
            await db.flush()
            held = await locks.held_by(db, op.id)
            node_id, status = op.node_id, op.status
            if status == OperationStatus.PENDING.value and not held:
                await self._finalize(db, op, OperationStatus.CANCELLED, "cancelled", now=now)
                await db.commit()
                self.kick(node_id)
                return OperationStatus.CANCELLED.value
            await db.commit()
        if status in m.IN_FLIGHT:
            # unknown: sent at once when the node is connected (an operation that went
            # unknown through silence may still run); the Resync of a later connection sends
            # it again if the entry still runs. The agent ignores a cancel for an id it does
            # not run.
            await self._send_cancel(node_id, op_id)
        # pending with locks: the preparation sees the request before sending.
        return status

    async def _send_cancel(self, node_id: UUID, op_id: UUID) -> None:
        conn = self._conn(node_id)
        if conn is None:
            return
        with contextlib.suppress(ConnectionClosedError):
            await conn.send(pb.Frame(cancel=pb.Cancel(operation_id=str(op_id))))

    async def close_as_failed(
        self,
        op_id: UUID,
        closed_by: str,
        *,
        confirm: Callable[[AsyncSession, Operation], Awaitable[None]] | None = None,
    ) -> None:
        """An administrator closes an ``unknown`` operation as failed; locks and grant end.
        ``confirm`` runs in the same transaction once the close is certain (the API spends
        the step-up code and writes the audit entry there)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.scalar(select(Operation).where(Operation.id == op_id).with_for_update())
            if op is None or op.type != m.TYPE_BACKUP:
                raise BackupRefusedError("operation not found", code="not_found", status=404)
            if op.status != OperationStatus.UNKNOWN.value:
                raise BackupRefusedError(
                    "only an operation with an unknown outcome can be closed", code="not_unknown"
                )
            op.closed_by = closed_by
            await self._finalize(
                db,
                op,
                OperationStatus.FAILED,
                "closed_by_admin",
                detail="closed by an administrator",
                now=now,
                grant_reason=GrantEndReason.REVOKED,
            )
            if confirm is not None:
                await confirm(db, op)
            node_id = op.node_id
            await db.commit()
        self.kick(node_id)

    async def _finalize(
        self,
        db: AsyncSession,
        op: Operation,
        status: OperationStatus,
        reason: str | None,
        *,
        detail: str | None = None,
        now: datetime,
        grant_reason: GrantEndReason = GrantEndReason.FINISHED,
    ) -> None:
        """Final state for an operation with no agent result: locks and grant end, steps
        close (caller commits)."""
        op.status = status.value
        op.finished_at = now
        op.failure_reason = reason if status != OperationStatus.SUCCEEDED else None
        if detail is not None:
            op.detail = clean_text(detail, 512)
        op.unknown_since = None
        await locks.release(db, op.id)
        await grants.end(
            db,
            op.id,
            GrantEndReason.CANCELLED if status == OperationStatus.CANCELLED else grant_reason,
            now,
        )
        await self._close_steps(db, op.id, failed_running=status != OperationStatus.CANCELLED)
        for name in ("metadata", "close"):
            await self._set_step(
                db, op.id, name, StepState.SKIPPED if name == "metadata" else StepState.DONE
            )
        self.progress.pop(op.id, None)

    # --- dispatch ---------------------------------------------------------------------------

    def kick(self, node_id: UUID) -> None:
        """Look for a backup to start on the node (cheap when there is none); the rounds
        follow the transition that called this (stage 8)."""
        self.spawn(self._pump(node_id))
        if self.runtime.schedules is not None:
            self.runtime.schedules.wake()

    async def _pump(self, node_id: UUID) -> None:
        lock = self._pumps.setdefault(node_id, asyncio.Lock())
        if lock.locked():
            self._again.add(node_id)
            return
        async with lock:
            while True:
                self._again.discard(node_id)
                progressed = await self._dispatch_next(node_id)
                if not progressed and node_id not in self._again:
                    return

    async def _dispatch_next(self, node_id: UUID) -> bool:
        conn = self._conn(node_id)
        if conn is None or self._resynced.get(node_id) != conn.id:
            return False
        now = utcnow()
        async with read_session(self.runtime.session_factory) as db:
            # A restore's safety copy runs under its parent's node lock (stage 10).
            holder_ids = {
                lk.operation_id for lk in await locks.holders(db, LockResource.NODE, node_id)
            }
            queued = list(
                await db.scalars(
                    select(Operation)
                    .where(
                        Operation.node_id == node_id,
                        Operation.type == m.TYPE_BACKUP,
                        Operation.status == OperationStatus.PENDING.value,
                    )
                    .order_by(Operation.created_at, Operation.id)
                )
            )
        for op in queued:
            if holder_ids and op.parent_id not in holder_ids:
                continue
            retry_at = (op.params or {}).get("retry_at")
            if retry_at and datetime.fromisoformat(retry_at) > now:
                continue
            return await self._start(op.id)
        return False

    async def _recheck(self, db: AsyncSession, op: Operation) -> tuple[str, str] | None:
        """Specification, delivery of operations: before sending, the round is active, the
        stack exists (on that node) and the node is not revoked."""
        # Stage 11 (Resolved 22): a backup queued in the restored catalog (manual or of a
        # round) is not sent while the central is held; it ends skipped. A restore's safety
        # copy (``parent_id``) runs under the restore's locks, unless its restore came with
        # the catalog too (that restore is closed without any step on the nodes).
        if op.parent_id is None:
            if await self.runtime.recovery_hold.held(db):
                return hold.REASON, hold.MESSAGE
        elif await hold.inherited(self.runtime.recovery_hold, db, op.created_at):
            return hold.REASON, hold.MESSAGE
        stack = await db.get(Stack, op.stack_id) if op.stack_id else None
        if stack is None or stack.deleted_at is not None:
            return "stack_deleted", "the stack was removed"
        if stack.node_id != op.node_id:
            return "stack_moved", "the stack is now on another node"
        if stack.status != StackStatus.PRESENT.value:
            return "stack_missing", "the stack is missing from its node"
        node = await db.get(Node, op.node_id)
        if node is None or node.deleted_at is not None or node.status != NodeStatus.ACTIVE.value:
            return "node_revoked", "the node is revoked or removed"
        if not await self._round_active(db, op):
            return "round_inactive", "the round of this backup is no longer active"
        return None

    async def _round_active(self, db: AsyncSession, op: Operation) -> bool:
        """A backup of a round is sent only while its run and round are active (stage 8,
        ``dispatch_allowed``). Manual backups have no round."""
        from ferryway_central.schedule.runs import dispatch_allowed

        return await dispatch_allowed(db, op)

    async def _start(self, op_id: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None or op.status != OperationStatus.PENDING.value:
                return False
            if op.cancel_requested_at is not None:
                await self._finalize(db, op, OperationStatus.CANCELLED, "cancelled", now=now)
                await db.commit()
                return True
            problem = await self._recheck(db, op)
            if problem is not None:
                await self._finalize(
                    db, op, OperationStatus.SKIPPED, problem[0], detail=problem[1], now=now
                )
                await self._audit_end(db, op)
                await db.commit()
                return True
            stack_id, destination_id = op.stack_id, _destination_of(op)
            assert stack_id is not None
        try:
            repo = await self.runtime.backup_storage.repository_for(stack_id, destination_id)
        except StorageError as err:
            await self._fail_unsent(op_id, err.code, str(err))
            return True
        async with self.runtime.session_factory() as db:
            # The repository row first (PostgreSQL): a stale-lock removal checking that the
            # repository is free holds it too, so the two never overlap (_unlock).
            await self._lock_repository_row(db, repo.id)
            # Compare-and-set before the locks: a cancel or the queue expiry that finalized
            # the operation meanwhile wins, and no lock is left on a final operation.
            claimed = await db.execute(
                update(Operation)
                .where(
                    Operation.id == op_id,
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.cancel_requested_at.is_(None),
                )
                .values(repository_id=repo.id)
                .execution_options(synchronize_session=False)
            )
            if getattr(claimed, "rowcount", 0) != 1:
                await db.rollback()
                return False
            op = await db.get(Operation, op_id)
            assert op is not None
            if op.parent_id is not None:
                # Stage 10 safety copy: the parent holds the node and repository locks.
                held = {
                    (lk.resource_type, lk.resource_id)
                    for lk in await locks.held_by(db, op.parent_id)
                }
                taken = (LockResource.NODE.value, op.node_id) in held and (
                    LockResource.REPOSITORY.value,
                    repo.id,
                ) in held
            else:
                taken = await locks.try_acquire(
                    db,
                    op.id,
                    [
                        (LockResource.NODE, op.node_id, LockMode.EXCLUSIVE),
                        (LockResource.REPOSITORY, repo.id, LockMode.SHARED),
                    ],
                )
            if not taken and op.parent_id is not None:
                # The parent took its locks when it began and nothing frees them for this
                # child: waiting would hold the node until the queue deadline. The stack's
                # destination changed after the restore began (or its locks are gone).
                await db.rollback()
                await self._fail_unsent(
                    op_id,
                    "destination_changed",
                    "the stack's destination changed during the restore; start it again",
                )
                return True
            if not taken:
                await db.rollback()
                return False  # prune or check on the repository: woken when it ends
            await self._set_step(db, op.id, "prepare", StepState.RUNNING, "central_checks")
            await db.commit()
        try:
            plan = await self._prepare(op_id, repo)
        except PrepareFailedError as err:
            await self._fail_unsent(op_id, err.code, str(err), err.subject)
            return True
        if plan.get("definition_only"):
            await self._definition_only(op_id, repo, plan)
        else:
            await self._send(op_id, repo, plan)
        return True

    async def _wait_final(self, op_id: UUID, timeout: timedelta) -> str | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout.total_seconds()
        pause = 0.05  # reads usually end within a second; then one query per second
        while loop.time() < deadline:
            async with read_session(self.runtime.session_factory) as db:
                status = await db.scalar(select(Operation.status).where(Operation.id == op_id))
            if status is None or status not in m.OPEN:
                return status
            await asyncio.sleep(pause)
            pause = min(1.0, pause * 2)
        return None

    async def _prepare(self, op_id: UUID, repo: RepositoryRef) -> dict[str, Any]:
        """Central preparation, the stack still running (specification, backup step 2)."""
        from ferryway_central.operations.dispatcher import OperationRefusedError

        ops = self.runtime.ops
        if ops is None:
            raise PrepareFailedError("operations are not available", code="unavailable")
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
            assert op is not None and op.stack_id is not None
            node_id, stack_id = op.node_id, op.stack_id
            destination_id = _destination_of(op)
        try:
            inventory_id = await ops.request_inventory(node_id, SYSTEM)
        except OperationRefusedError as err:
            raise PrepareFailedError(str(err), code=err.code) from None
        if await self._wait_final(inventory_id, m.READ_WAIT) != OperationStatus.SUCCEEDED.value:
            raise PrepareFailedError(
                "the node did not send a fresh inventory; check that its agent runs",
                code="inventory_failed",
            )
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            problem = await self._recheck(db, op)
        if problem is not None:
            raise PrepareFailedError(problem[1], code=problem[0])
        read_ok = False
        try:
            read_id, _ = await ops.request_definition_read(stack_id, SYSTEM)
            status = await self._wait_final(read_id, m.READ_WAIT)
            read_ok = status == OperationStatus.SUCCEEDED.value
        except OperationRefusedError:
            read_ok = False
        notes: list[str] = []
        async with read_session(self.runtime.session_factory) as db:
            stack = await db.get(Stack, stack_id)
            assert stack is not None
            version = await bundles.latest(db, stack_id)
            if version is None:
                raise PrepareFailedError(
                    "the stack definition could not be read; open the stack page and read it again",
                    code="definition_missing",
                )
            if not read_ok:
                notes.append(f"definition_read_failed:{version.version}")  # a code (web text)
            comps = list(
                await db.scalars(
                    select(Component).where(
                        Component.stack_id == stack_id, Component.present.is_(True)
                    )
                )
            )
            volumes, binds = included_data(comps)
            containers = sorted(c.key for c in comps if c.kind == ComponentKind.CONTAINER.value)
            docker_root = await db.scalar(
                select(NodeInventory.docker_root_dir).where(NodeInventory.node_id == node_id)
            )
            unsafe = _unsafe_component_of(comps, docker_root)
            if unsafe is not None:
                raise PrepareFailedError(unsafe[0], code="unsafe_path", subject=unsafe[1])
            parent = await db.scalar(
                select(BackupCopy.data_snapshot_id)
                .where(
                    BackupCopy.stack_id == stack_id,
                    BackupCopy.repository_id == repo.id,
                    BackupCopy.status.in_(LIVE_COPY_STATES),  # stage 9: never a forgotten one
                    BackupCopy.definition_only.is_(False),  # an empty tree is no parent
                    BackupCopy.hot.is_(False),  # phase 2: a hot pre-copy is never a parent
                    BackupCopy.kind != CopyKind.IMAGE.value,
                )
                .order_by(BackupCopy.created_at.desc())
                .limit(1)
            )
            plan = {
                "stack_key": stack.key,
                "volumes": volumes,
                "binds": binds,
                "containers": containers,
                "parent_snapshot_id": parent or "",
                "downtime_limit_s": max(60, stack.max_downtime_minutes * 60),
                "full_check": stack.full_check,
                # The copies a restore or a migration asks for never wait for an answer.
                "check_downtime": op.copy_kind in (CopyKind.MANUAL.value, CopyKind.SCHEDULED.value),
                "health_timeout_s": max(30, stack.health_timeout_minutes * 60),
                "definition_version_id": str(version.id),
                "definition_version": version.version,
            }
        # Owner decision of 11 Dec: a stack with nothing to copy (no volume or bind folder, or
        # all excluded) still gets a copy, with its definition only (_definition_only).
        plan["definition_only"] = not volumes and not binds
        if not containers:
            raise PrepareFailedError("the stack has no container", code="stack_missing")
        storage = self.runtime.backup_storage
        try:
            await storage.ensure_repository(repo.id, destination_id)
            space = await storage.space(repo.id)
        except StorageError as err:
            raise PrepareFailedError(str(err), code=err.code) from None
        if space.free_bytes is not None and space.free_bytes < MIN_FREE_BYTES:
            raise PrepareFailedError(
                "the destination is almost full; free some space or choose another destination",
                code="destination_full",
            )
        plan["notes"] = notes
        return plan

    async def _fail_unsent(
        self, op_id: UUID, code: str, message: str, subject: str | None = None
    ) -> None:
        """Failure before the frame left: the stack was never touched."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None or op.status != OperationStatus.PENDING.value:
                await locks.release(db, op_id)  # finalized meanwhile (cancel, expiry)
                await db.commit()
                return
            if op.cancel_requested_at is not None:
                await self._finalize(db, op, OperationStatus.CANCELLED, "cancelled", now=now)
                await db.commit()
                return
            if code == "round_inactive":
                # Stage 8: the round was disabled, deleted or changed during the preparation.
                # Skipped with no alert, as the same re-check in _start and _send.
                await self._finalize(db, op, OperationStatus.SKIPPED, code, detail=message, now=now)
                await self._audit_end(db, op)
                await db.commit()
                return
            # Step messages are codes the web translates; the English text stays in the detail.
            step = f"{code}:{subject}" if subject else code
            await self._set_step(db, op.id, "prepare", StepState.FAILED, step)
            await self._finalize(db, op, OperationStatus.FAILED, code, detail=message, now=now)
            op.result = {"outcome": "failed", "failure": code, "stack_touched": False}
            ref = await self._ref(db, op)
            await self._audit_end(db, op)
            await db.commit()
        await self.runtime.backup_alerts.backup_failed(ref, code, False)

    async def _send(self, op_id: UUID, repo: RepositoryRef, plan: dict[str, Any]) -> None:
        keys = self.runtime.keys
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None or op.status != OperationStatus.PENDING.value:
                await locks.release(db, op_id)  # finalized meanwhile (cancel, expiry)
                await db.commit()
                return
            if op.cancel_requested_at is not None:
                await self._finalize(db, op, OperationStatus.CANCELLED, "cancelled", now=now)
                await db.commit()
                return
            problem = await self._recheck(db, op)
            if problem is not None:
                await self._finalize(
                    db, op, OperationStatus.SKIPPED, problem[0], detail=problem[1], now=now
                )
                await self._audit_end(db, op)
                await db.commit()
                return
            conn = self._ready_conn(op.node_id)
            if conn is None or keys is None:
                # The node went away during the preparation, or reconnected and its Resync
                # is not processed yet: back in the queue (the Resync kicks the queue).
                await locks.release(db, op.id)
                await self._set_step(db, op.id, "prepare", StepState.PENDING)
                await db.commit()
                return
            delivery = now + m.DELIVERY_DEADLINE
            refused: StorageError | None = None
            try:
                # Stage 5: the grant and its commit exclude the central's maintenance.
                async with grants.granting(repo.id):
                    await grants.create(
                        db,
                        operation=op,
                        repository_id=repo.id,
                        expires_at=grants.backup_expiry(
                            delivery,
                            m.HOT_LIMIT,
                            timedelta(seconds=int(plan["downtime_limit_s"])),
                        ),
                        now=now,
                    )
                    notes = plan.pop("notes", [])
                    op.params = {**(op.params or {}), **plan, "retry_at": None}
                    op.status = OperationStatus.SENT.value
                    op.sent_at = now
                    op.deadline_at = delivery
                    if notes:
                        await self._set_step(
                            db, op.id, "prepare", StepState.RUNNING, "; ".join(notes)
                        )
                    node_id, stack_id = op.node_id, op.stack_id
                    await db.commit()
            except StorageError as err:
                await db.rollback()
                refused = err
        if refused is not None:
            await self._fail_unsent(op_id, refused.code, str(refused))
            return
        frame = pb.Operation(
            operation_id=str(op_id),
            type=m.TYPE_BACKUP,
            deadline_unix_ms=_ms(delivery),
            backup=pb.BackupParams(
                stack_key=plan["stack_key"],
                stack_id=str(stack_id),
                volumes=plan["volumes"],
                binds=plan["binds"],
                containers=plan["containers"],
                repository_url=await self._repository_url(repo),
                repository_password=keys.repository_password(repo.id),
                parent_snapshot_id=plan["parent_snapshot_id"],
                downtime_limit_s=int(plan["downtime_limit_s"]),
                hot_limit_s=int(m.HOT_LIMIT.total_seconds()),
                full_check=bool(plan["full_check"]),
                check_downtime=bool(plan["check_downtime"]),
                health_timeout_s=int(plan["health_timeout_s"]),
            ),
        )
        try:
            await conn.send(pb.Frame(operation=frame))
        except ConnectionClosedError:
            await self._to_unknown([op_id], "node_disconnected")
        del frame
        log.info("backup %s sent to node %s", op_id, node_id)

    async def _definition_only(
        self, op_id: UUID, repo: RepositoryRef, plan: dict[str, Any]
    ) -> None:
        """A copy of a stack with nothing to copy (owner decision of 11 Dec; stage 6 design,
        "Definition-only copy"). No frame goes to the node and the stack is never stopped: the
        central writes an empty data snapshot with the agent's tags and host
        (:func:`metadata.write_empty_data`), then applies the result as an agent's, so the copy
        row, the alerts, the round and the metadata snapshot (the definition) follow the usual
        path. The operation stays ``pending`` (its locks held) until the result is applied: a
        crash in between leaves it queued, and the next run reuses the snapshot."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
            if op is None or op.status != OperationStatus.PENDING.value:
                await locks.release(db, op_id)  # finalized meanwhile (cancel, expiry)
                await db.commit()
                return
            if op.cancel_requested_at is not None:
                await self._finalize(db, op, OperationStatus.CANCELLED, "cancelled", now=now)
                await db.commit()
                return
            problem = await self._recheck(db, op)
            if problem is not None:
                await self._finalize(
                    db, op, OperationStatus.SKIPPED, problem[0], detail=problem[1], now=now
                )
                await self._audit_end(db, op)
                await db.commit()
                return
            notes = plan.pop("notes", [])
            op.params = {**(op.params or {}), **plan, "retry_at": None}
            if notes:
                await self._set_step(db, op.id, "prepare", StepState.RUNNING, "; ".join(notes))
            node_id, stack_id = op.node_id, op.stack_id
            assert stack_id is not None
            await db.commit()
        started = utcnow()
        try:
            async with LOCKS.central_writer(repo.id):
                summary = await metadata.write_empty_data(
                    self.runtime, repo.id, host=str(node_id), stack_id=stack_id, op_tag=str(op_id)
                )
        except RepositoryBusyError:
            await self._fail_unsent(op_id, "repository_busy", "the repository is being maintained")
            return
        except (ResticError, StorageError, OSError) as err:
            code = getattr(err, "code", "") or "restic_failed"
            if isinstance(err, ResticError):
                code = "repository_locked" if code == "locked" else "restic_failed"
            message = "the definition could not be written to the destination"
            log.warning("backup %s: %s (%s)", op_id, message, code)
            await self._fail_unsent(op_id, code, message)
            return
        snapshot = str(summary.get("snapshot_id") or "")
        if not m.snapshot_id_ok(snapshot):
            await self._fail_unsent(op_id, "restic_failed", "restic reported no snapshot id")
            return
        at = _ms(utcnow())
        steps = [
            pb.BackupStepEvent(operation_id=str(op_id), step=name, state=state, at_unix_ms=at)
            for name, state in (
                ("prepare", "done"),
                ("stop", "skipped"),
                ("copy", "done"),
                ("start", "skipped"),
                ("health", "skipped"),
            )
        ]
        steps[2].detail = "definition_only"

        def number(key: str) -> int:
            value = summary.get(key)
            return value if isinstance(value, int) and value > 0 else 0

        duration = summary.get("total_duration")
        br = pb.BackupResult(
            snapshot_id=snapshot,
            complete=True,
            stack_touched=False,
            restic_exit_code=0,
            steps=steps,
            summary=pb.BackupResticSummary(
                total_files_processed=number("total_files_processed"),
                total_bytes_processed=number("total_bytes_processed"),
                data_added=number("data_added"),
                data_added_packed=number("data_added_packed"),
                total_duration_s=float(duration) if isinstance(duration, int | float) else 0.0,
                backup_start=str(summary.get("backup_start") or ""),
                backup_end=str(summary.get("backup_end") or ""),
            ),
        )
        await self._apply_result(
            node_id,
            op_id,
            pb.OPERATION_OUTCOME_SUCCEEDED,
            "",
            br,
            definition_only=True,
            sent_at=started,
        )

    async def _repository_url(self, repo: RepositoryRef) -> str:
        """``https://<agent endpoint>/repo/<destination>/<repository>/``: the same host and
        port as the agent's central address (stage 6 central contract)."""
        from ferryway_central import settings_store

        async with self.runtime.session_factory() as db:
            host = await settings_store.get(db, settings_store.AGENT_HOST)
            port = await settings_store.get(db, settings_store.AGENT_PORT)
        authority = host or "localhost"
        if ":" in authority and not authority.startswith("["):
            authority = f"[{authority}]"
        if port and port != 443:
            authority = f"{authority}:{port}"
        return f"https://{authority}/repo/{repo.destination_id}/{repo.id}/"

    # --- frames from the agent --------------------------------------------------------------

    async def _own_op(self, db: AsyncSession, conn: Connection, op_id: UUID) -> Operation | None:
        # Row lock (PostgreSQL; SQLite serialises writers): a close or cancel that commits
        # meanwhile is seen, never overwritten by a status read before it.
        op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
        if op is None or op.type != m.TYPE_BACKUP or op.node_id != conn.node_id:
            return None
        return op

    async def on_accepted(self, conn: Connection, op_id: UUID) -> None:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await self._own_op(db, conn, op_id)
            if op is None or op.status not in (
                OperationStatus.SENT.value,
                OperationStatus.UNKNOWN.value,
            ):
                return
            op.status = OperationStatus.RUNNING.value
            op.started_at = op.started_at or now
            op.unknown_since = None
            op.unknown_alerted_at = None  # a new unknown period alerts again
            cancel = op.cancel_requested_at is not None
            await db.commit()
        if cancel:
            await self._send_cancel(conn.node_id, op_id)

    async def on_rejected(self, conn: Connection, msg: pb.OperationRejected) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        now = utcnow()
        detail = clean_text(msg.detail, 256)
        async with self.runtime.session_factory() as db:
            op = await self._own_op(db, conn, op_id)
            if op is None or op.status not in (
                OperationStatus.SENT.value,
                OperationStatus.UNKNOWN.value,
            ):
                return
            if msg.reason == pb.REJECT_REASON_DUPLICATE:
                # The agent has the id in its journal: the Resync tells the outcome. It was
                # accepted once, so it is never sent again.
                op.status = OperationStatus.UNKNOWN.value
                op.started_at = op.started_at or now
                op.unknown_since = op.unknown_since or now
                op.detail = "duplicate"
                await db.commit()
                return
            if msg.reason == pb.REJECT_REASON_BUSY:
                op.status = OperationStatus.PENDING.value
                op.params = {
                    **(op.params or {}),
                    "retry_at": (now + m.BUSY_RETRY).isoformat(),
                }
                op.deadline_at = datetime.fromisoformat(
                    (op.params or {}).get("queue_deadline") or (now + m.QUEUE_DEADLINE).isoformat()
                )
                op.sent_at = None
                await locks.release(db, op.id)
                await grants.end(db, op.id, GrantEndReason.CANCELLED, now)
                await self._set_step(db, op.id, "prepare", StepState.PENDING, "node_busy")
                await db.commit()
                return
            code = {
                pb.REJECT_REASON_UNKNOWN_TYPE: "agent_outdated",
                pb.REJECT_REASON_EXPIRED: "expired",
                pb.REJECT_REASON_INVALID: "invalid",
            }.get(msg.reason, "rejected")
            await self._set_step(db, op.id, "prepare", StepState.FAILED, code)
            await self._finalize(db, op, OperationStatus.FAILED, code, detail=detail, now=now)
            op.result = {"outcome": "failed", "failure": code, "stack_touched": False}
            ref = await self._ref(db, op)
            await self._audit_end(db, op)
            await db.commit()
        await self.runtime.backup_alerts.backup_failed(ref, code, False)
        self.kick(conn.node_id)

    async def on_progress(self, conn: Connection, msg: pb.Progress) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None or not await self.owns(op_id):
            return
        async with self.runtime.session_factory() as db:
            op = await self._own_op(db, conn, op_id)
            if op is None or op.status in m.FINAL:
                return
            cancel = self._revive(op, utcnow())
            await db.commit()
        if cancel:
            await self._send_cancel(conn.node_id, op_id)
        self.progress[op_id] = {
            "step": clean_text(msg.step, 32),
            "percent": max(-1, min(100, msg.percent)),
            "bytes_done": max(0, msg.bytes_done),
            "total_bytes": max(0, msg.total_bytes),
            "files_done": msg.files_done,
            "total_files": msg.total_files,
            "seconds_remaining": msg.seconds_remaining,
            "at": utcnow().isoformat(),
        }

    async def on_step(self, conn: Connection, ev: pb.BackupStepEvent) -> None:
        op_id = _uuid(ev.operation_id)
        if op_id is None or ev.step not in m.AGENT_STEPS or ev.state not in m.STEP_STATES:
            return
        async with self.runtime.session_factory() as db:
            op = await self._own_op(db, conn, op_id)
            if op is None or op.status in m.FINAL:
                return
            cancel = self._revive(op, utcnow())
            await self._set_step(
                db,
                op_id,
                ev.step,
                StepState(ev.state),
                clean_text(ev.detail, 512) or None,
                m.ms_time(ev.at_unix_ms),
            )
            await db.commit()
        if cancel:
            await self._send_cancel(conn.node_id, op_id)

    async def _password_of(self, op: Operation) -> str | None:
        keys = self.runtime.keys
        if keys is None or op.repository_id is None:
            return None
        return keys.repository_password(op.repository_id)

    async def on_logs(self, conn: Connection, msg: pb.LogLines) -> None:
        """Store the lines that continue the stored sequence, then acknowledge the highest
        contiguous seq (also for a finished operation, so the agent stops resending)."""
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        async with self.runtime.session_factory() as db:
            op = await self._own_op(db, conn, op_id)
            if op is None:
                return
            cancel = self._revive(op, utcnow()) if msg.lines else False
            last = self._log_last.get(op_id)
            if last is None:
                last = int(
                    await db.scalar(
                        select(func.coalesce(func.max(OperationLog.seq), 0)).where(
                            OperationLog.operation_id == op_id
                        )
                    )
                    or 0
                )
            password = await self._password_of(op)
            for line in sorted(msg.lines, key=lambda x: x.seq):
                if line.seq <= last:
                    continue
                if line.seq != last + 1:
                    break  # a gap: the agent resends after the acknowledgement
                last = line.seq
                if line.seq > m.MAX_LOG_LINES + 1:
                    continue  # acknowledged, not stored
                text = clean_text(line.text, m.MAX_LOG_TEXT)
                if password and password in line.text:
                    text = "[line withheld: it contained a secret]"
                db.add(
                    OperationLog(
                        operation_id=op_id,
                        seq=line.seq,
                        at=m.ms_time(line.at_unix_ms) or utcnow(),
                        level=_LEVELS.get(line.level, "info"),
                        text=text,
                    )
                )
            await db.commit()
        self._log_last[op_id] = last
        if cancel:
            await self._send_cancel(conn.node_id, op_id)
        if last > 0:
            with contextlib.suppress(ConnectionClosedError):
                await conn.send(pb.Frame(log_ack=pb.LogAck(operation_id=str(op_id), seq=last)))

    async def on_result(self, conn: Connection, msg: pb.OperationResult) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        br = msg.backup if msg.WhichOneof("typed_result") == "backup" else None
        acked = await self._apply_result(conn.node_id, op_id, msg.outcome, msg.detail, br)
        if acked:
            with contextlib.suppress(ConnectionClosedError):
                await conn.send(
                    pb.Frame(backup_result_ack=pb.BackupResultAck(operation_id=str(op_id)))
                )

    async def _apply_result(
        self,
        node_id: UUID,
        op_id: UUID,
        outcome: int,
        detail: str,
        br: pb.BackupResult | None,
        *,
        definition_only: bool = False,
        sent_at: datetime | None = None,
    ) -> bool:
        """Store a result once; True when the agent may forget it (stored now or before).
        ``definition_only``: the central's own result of a definition-only copy, whose write
        began at ``sent_at``."""
        now = utcnow()
        copy_id: UUID | None = None
        alerts: list[tuple[str, Any]] = []
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
            if op is None:
                return True  # expired from the catalogue: nothing to store
            if op.type != m.TYPE_BACKUP or op.node_id != node_id:
                return False
            if op.result is not None and op.result.get("from_agent"):
                return True
            summary = m.result_summary(outcome, detail, br)
            summary["from_agent"] = True
            if definition_only:
                if op.status != OperationStatus.PENDING.value:
                    return True  # finalized while the snapshot was written (cancel, expiry)
                if op.cancel_requested_at is not None:
                    # Cancelled while the snapshot was written: the operation ends cancelled
                    # and the orphan scan records the snapshot as a copy, as for an agent's.
                    await self._finalize(db, op, OperationStatus.CANCELLED, "cancelled", now=now)
                    await db.commit()
                    return True
                summary["definition_only"] = True
                op.sent_at = sent_at or now
            late = op.status in m.FINAL
            state = OperationStatus(m.outcome_state(outcome))
            failure = summary.get("failure")
            if state == OperationStatus.SUCCEEDED:
                failure = None
            elif state == OperationStatus.CANCELLED:
                failure = "cancelled"
            elif not failure or failure in ("none", "unspecified"):
                failure = "timed_out" if outcome == pb.OPERATION_OUTCOME_TIMED_OUT else "failed"
            if br is not None:
                for ev in br.steps:
                    if ev.step in m.AGENT_STEPS and ev.state in m.STEP_STATES and not late:
                        await self._set_step(
                            db,
                            op.id,
                            ev.step,
                            StepState(ev.state),
                            clean_text(ev.detail, 512) or None,
                            m.ms_time(ev.at_unix_ms),
                        )
            snapshot = (br.snapshot_id if br is not None else "").strip()
            if snapshot and not m.snapshot_id_ok(snapshot):
                # Never stored nor used as a parent: the copy is not recorded.
                log.warning("backup %s: the node reported a malformed snapshot id", op.id)
                summary["snapshot_id"] = ""
                summary["warnings"] = [*(summary.get("warnings") or []), "invalid_snapshot_id"]
                snapshot = ""
            if snapshot and op.repository_id is not None:
                # One snapshot is one copy: the id of a copy the catalogue already holds is
                # never recorded again (retention forgets by id, so the new copy would take
                # the older one's data with it).
                reused = await db.scalar(
                    select(BackupCopy.id).where(
                        BackupCopy.repository_id == op.repository_id,
                        BackupCopy.data_snapshot_id == snapshot,
                        or_(BackupCopy.operation_id.is_(None), BackupCopy.operation_id != op.id),
                    )
                )
                if reused is not None:
                    log.warning("backup %s: the node reported another copy's snapshot id", op.id)
                    summary["snapshot_id"] = ""
                    summary["warnings"] = [*(summary.get("warnings") or []), "snapshot_reused"]
                    snapshot = ""
            if snapshot and op.repository_id is not None and op.stack_id is not None:
                existing_copy = await db.scalar(
                    select(BackupCopy).where(BackupCopy.operation_id == op.id)
                )
                existing = existing_copy.id if existing_copy is not None else None
                params = op.params or {}
                version_id = _uuid(str(params.get("definition_version_id") or ""))
                if (
                    existing_copy is not None
                    and br is not None
                    and existing_copy.data_snapshot_id == snapshot
                ):
                    # Recorded by the orphan scan before the result: the result is the
                    # authority on completeness, downtime and counts.
                    existing_copy.complete = br.complete
                    existing_copy.unreadable_count = br.unreadable_count
                    existing_copy.downtime_ms = br.downtime_ms if br.stack_touched else None
                    existing_copy.size_bytes = br.summary.total_bytes_processed
                    existing_copy.data_added_bytes = m.data_added(br)
                    existing_copy.file_count = br.summary.total_files_processed
                    existing_copy.duration_s = br.summary.total_duration_s
                    existing_copy.definition_version_id = (
                        existing_copy.definition_version_id or version_id
                    )
                    existing_copy.definition_only = existing_copy.definition_only or definition_only
                if existing is None and br is not None:
                    copy = BackupCopy(
                        stack_id=op.stack_id,
                        repository_id=op.repository_id,
                        operation_id=op.id,
                        node_id=op.node_id,
                        kind=op.copy_kind or CopyKind.MANUAL.value,
                        data_snapshot_id=clean_text(snapshot, 64),
                        snapshot_time=m.parse_time(br.summary.backup_end) or now,
                        size_bytes=br.summary.total_bytes_processed,
                        data_added_bytes=m.data_added(br),
                        file_count=br.summary.total_files_processed,
                        duration_s=br.summary.total_duration_s,
                        complete=br.complete,
                        unreadable_count=br.unreadable_count,
                        definition_version_id=version_id,
                        downtime_ms=br.downtime_ms if br.stack_touched else None,
                        status=CopyStatus.META_PENDING.value,
                        created_at=now,
                        restore_id=op.restore_id,
                        definition_only=definition_only,
                        migration_id=op.migration_id,
                    )
                    try:
                        async with db.begin_nested():
                            db.add(copy)
                            await db.flush()
                    except IntegrityError:
                        # Another copy recorded this snapshot meanwhile (unique repository and
                        # snapshot): handled like a reused id above.
                        log.warning("backup %s: the snapshot id was recorded meanwhile", op.id)
                        summary["snapshot_id"] = ""
                        summary["warnings"] = [
                            *(summary.get("warnings") or []),
                            "snapshot_reused",
                        ]
                        copy_id = None
                    else:
                        copy_id = copy.id
                else:
                    copy_id = existing
            op.result = summary
            warnings = len(summary.get("warnings") or []) + (
                1 if br is not None and br.unreadable_count else 0
            )
            ref = await self._ref(db, op)
            if late:
                await audit.record(
                    db,
                    action="backup.late_result",
                    target=f"operation:{op.id}",
                    detail={"state": op.status, "outcome": state.value, "failure": failure},
                )
            else:
                op.status = state.value
                op.finished_at = now
                op.failure_reason = failure
                op.detail = clean_text(detail, 512) or op.detail
                op.warnings = warnings
                op.unknown_since = None
                await self._close_steps(db, op.id, failed_running=True)
                await locks.release(db, op.id, LockResource.NODE)
                if copy_id is None:
                    await locks.release(db, op.id)
                    await self._set_step(db, op.id, "metadata", StepState.SKIPPED)
                    await self._set_step(db, op.id, "close", StepState.DONE)
                else:
                    # The repository lock stays until the first metadata attempt ends.
                    self._meta_holds.add(op.id)
                    await self._set_step(db, op.id, "metadata", StepState.RUNNING)
                await grants.end(db, op.id, GrantEndReason.FINISHED, now)
                await self._audit_end(db, op)
            await db.commit()
        self.progress.pop(op_id, None)
        self._log_last.pop(op_id, None)
        if not late:
            if state == OperationStatus.FAILED and failure != "preflight_locked":
                alerts.append(("failed", failure))
            elif state == OperationStatus.SUCCEEDED:
                alerts.append(("succeeded", None))
            if br is not None and br.stack_touched and br.healthy_at_unix_ms == 0:
                down = [(c.name, c.health or c.status) for c in br.containers if not c.up]
                alerts.append(("not_restarted", down))
            elif br is not None and br.stack_touched:
                alerts.append(("restarted", None))
            if br is not None and snapshot and not br.complete:
                alerts.append(("incomplete", br.unreadable_count))
            elif br is not None and snapshot:
                alerts.append(("complete", None))
            hooks = self.runtime.backup_alerts
            for kind, value in alerts:
                if kind == "failed":
                    await hooks.backup_failed(ref, str(value), bool(br and br.stack_touched))
                elif kind == "not_restarted":
                    await hooks.stack_not_restarted(ref, list(value))
                elif kind == "incomplete":
                    await hooks.copy_incomplete(ref, int(value))
                # A condition that is over resolves its alert (stage 7 closes open ones only).
                elif kind == "succeeded":
                    await hooks.backup_succeeded(ref)
                elif kind == "restarted":
                    await hooks.stack_restarted(ref)
                else:
                    await hooks.copy_complete(ref)
        after: Callable[[], Coroutine[Any, Any, Any]] | None = None
        if not late:
            if failure == "preflight_locked":
                after = partial(self._stale_lock_retry, op_id)
            elif br is not None and br.stale_lock_possible:
                after = partial(self._unlock_if_free, op_id)
        if copy_id is not None:
            # The stale lock is removed only after the metadata attempt released the
            # repository lock of this operation.
            self.spawn(self._metadata_then(copy_id, op_id, after))
        elif after is not None:
            self.spawn(after())
        self.kick(node_id)
        return True

    async def _metadata_then(
        self,
        copy_id: UUID,
        op_id: UUID,
        after: Callable[[], Coroutine[Any, Any, Any]] | None,
    ) -> None:
        try:
            await self._metadata(copy_id, op_id)
        finally:
            # An unexpected error must not keep the repository lock: the sweep frees it.
            self._meta_holds.discard(op_id)
            if after is not None:
                await after()

    async def _audit_end(self, db: AsyncSession, op: Operation) -> None:
        await audit.record(
            db,
            action="backup.finish",
            outcome="success" if op.status == OperationStatus.SUCCEEDED.value else "failure",
            target=f"stack:{op.stack_id}",
            detail={
                "operation": str(op.id),
                "state": op.status,
                "reason": op.failure_reason,
            },
        )

    async def _metadata(self, copy_id: UUID, op_id: UUID | None) -> bool:
        if copy_id in self._meta_busy:
            return False
        self._meta_busy.add(copy_id)
        ok = True
        message: str | None = None
        try:
            # Stage 9: never while the central maintains the repository (a restic lock it
            # finds then is stale only if no central writer is on the repository).
            repository_id = await self._copy_repository(copy_id)
            async with (
                LOCKS.central_writer(repository_id)
                if repository_id is not None
                else contextlib.nullcontext()
            ):
                await metadata.write(self.runtime, copy_id)
        except RepositoryBusyError:
            ok = False
            message = "repository_busy"
        except metadata.DataSnapshotMismatchError:
            ok = False
            message = "data_snapshot_mismatch"
            await self._drop_unverified_copy(copy_id)
        except metadata.MetadataError as err:
            ok = False
            message = str(err)
            log.warning("metadata snapshot of copy %s not written: %s", copy_id, err)
        except Exception as err:
            # Any other error (a definition that no longer decrypts, a malformed archive):
            # a failed attempt like the others, never a step left running. Only the type is
            # logged: the text could carry definition content.
            ok = False
            message = metadata.UNEXPECTED
            log.error(
                "metadata snapshot of copy %s not written: unexpected %s",
                copy_id,
                type(err).__name__,
            )
            with contextlib.suppress(Exception):
                await metadata.record_failure(self.runtime, copy_id, message)
        finally:
            self._meta_busy.discard(copy_id)
        if op_id is None:
            return ok
        holds = op_id in self._meta_holds
        try:
            async with self.runtime.session_factory() as db:
                op = await db.get(Operation, op_id)
                if op is not None:
                    await self._set_step(
                        db,
                        op_id,
                        "metadata",
                        StepState.DONE if ok else StepState.FAILED,
                        None
                        if ok
                        else (message if message == "data_snapshot_mismatch" else "metadata_retry"),
                    )
                    await self._set_step(db, op_id, "close", StepState.DONE)
                    if holds and op.status in m.FINAL:
                        await locks.release(db, op_id)
                await db.commit()
        finally:
            # From here on the sweep frees what a crash between the copy and this release
            # would have left.
            if holds:
                self._meta_holds.discard(op_id)
        return ok

    async def write_metadata(self, copy_id: UUID) -> bool:
        """The metadata snapshot of a copy recorded by another stage (phase 2: the hot and
        final copies of a migration); retried by the sweep like any ``meta_pending`` copy."""
        return await self._metadata(copy_id, None)

    async def _copy_repository(self, copy_id: UUID) -> UUID | None:
        async with self.runtime.session_factory() as db:
            return await db.scalar(select(BackupCopy.repository_id).where(BackupCopy.id == copy_id))

    async def _drop_unverified_copy(self, copy_id: UUID) -> None:
        """The node reported a data snapshot that is not its own for the operation (another
        copy's id, or one with other tags or another host): the copy row is removed, never
        kept (retention forgets by id: a reused id would delete the other copy's data), the
        operation gets a warning and the "unknown copy" alert is raised. A real snapshot of
        the operation, if any, is found again by the orphan scan."""
        async with self.runtime.session_factory() as db:
            copy = await db.get(BackupCopy, copy_id)
            if copy is None or copy.status != CopyStatus.META_PENDING.value:
                return
            repository_id, snapshot_id = copy.repository_id, copy.data_snapshot_id
            op = await db.get(Operation, copy.operation_id) if copy.operation_id else None
            tag = str(copy.operation_id or "")
            await db.delete(copy)
            if op is not None:
                result = dict(op.result or {})
                result["warnings"] = [*(result.get("warnings") or []), "snapshot_not_verified"]
                op.result = result
                op.warnings = (op.warnings or 0) + 1
            await audit.record(
                db,
                action="backup.copy_refused",
                outcome="failure",
                target=f"repository:{repository_id}",
                detail={"operation": tag, "reason": "data_snapshot_mismatch"},
            )
            await db.commit()
        log.warning("backup %s: the reported data snapshot is not its own: copy removed", tag)
        await self._alert_unknown_copy(repository_id, {"id": snapshot_id}, tag)

    async def _alert_unknown_copy(
        self, repository_id: UUID, snap: dict[str, Any], tag: str
    ) -> None:
        """The "unknown copy" alert, once per snapshot: stored in ``unknown_snapshots``
        (stage 9), so a restart does not raise it again and an acknowledged one stays quiet."""
        async with self.runtime.session_factory() as db:
            row, new = await unknown_snapshots.record(db, repository_id, snap, utcnow())
            # The stored id: stage 9 closes the alert with it, so both use the same key.
            snapshot_id = row.snapshot_id
            await db.commit()
        if new:
            await self.runtime.backup_alerts.unknown_copy(repository_id, snapshot_id, tag)

    async def unknown_copy(self, repository_id: UUID, snapshot_id: str, tag: str) -> None:
        """The same alert for a snapshot another part of the central refused (phase 2)."""
        await self._alert_unknown_copy(repository_id, {"id": snapshot_id}, tag)

    # --- stale locks ------------------------------------------------------------------------

    @staticmethod
    async def _lock_repository_row(db: AsyncSession, repository_id: UUID) -> None:
        """``SELECT ... FOR UPDATE`` on the repository row (no-op on SQLite, where writers are
        serialised): the free check and the lock taken after it are atomic against a backup
        start, which takes the same row lock before its shared repository lock."""
        await db.execute(
            select(Repository.id).where(Repository.id == repository_id).with_for_update()
        )

    async def _repository_free(
        self, db: AsyncSession, repository_id: UUID, except_op: UUID
    ) -> bool:
        holders = await locks.holders(db, LockResource.REPOSITORY, repository_id)
        if any(lock.operation_id != except_op for lock in holders):
            return False
        busy = await db.scalar(
            select(func.count())
            .select_from(Operation)
            .where(
                Operation.repository_id == repository_id,
                Operation.status.in_(m.IN_FLIGHT),
                Operation.id != except_op,
            )
        )
        if busy:
            return False
        active = await grants.active_on_repository(db, repository_id, utcnow())
        return not [g for g in active if g != except_op]

    async def _unlock(self, op_id: UUID) -> Operation | None:
        """``unlock --remove-all`` when no other operation holds or uses the repository,
        holding the repository lock exclusively meanwhile (a backup dispatched during the
        unlock would lose its live restic lock); returns the operation when the lock was
        removed.

        Both layers of the repository lock are held, as stage 9 maintenance holds them
        (:mod:`ferryway_central.maintenance.locks`): the exclusive ``resource_locks`` row, then
        the in-memory mark of :data:`~ferryway_central.destinations.locks.LOCKS`, refused while
        the central itself writes to the repository (the metadata retry) or maintains it. While
        marked, no grant is created and no central write starts."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None or op.repository_id is None:
                return None
            repository_id, node_id = op.repository_id, op.node_id
            if await self.runtime.recovery_hold.held(db):
                # After a restore from the catalog the lock may be the old central's (or one
                # of its nodes'), live: kept until the old central is confirmed off.
                await db.commit()
                log.info("stale lock on repository %s kept: recovery hold", repository_id)
                return None
            await self._lock_repository_row(db, repository_id)
            if not await self._repository_free(db, repository_id, op.id):
                log.info("stale lock on repository %s kept: it is in use", repository_id)
                return None
            await locks.release(db, op.id)  # a shared lock of its own is not an upgrade
            if not await locks.try_acquire(
                db, op.id, [(LockResource.REPOSITORY, repository_id, LockMode.EXCLUSIVE)]
            ):
                await db.rollback()
                return None
            self._unlock_holds.add(op.id)
            await db.commit()
        marked = False
        try:
            async with LOCKS.guard(repository_id):
                if not LOCKS.in_maintenance(repository_id) and not LOCKS.has_writers(repository_id):
                    marked = LOCKS.mark(repository_id)
            if not marked:
                # The central's own restic lock may be live: keep it.
                log.info("stale lock on repository %s kept: the central uses it", repository_id)
                return None
            await self.runtime.backup_storage.restic(repository_id).unlock_remove_all()
        except (ResticError, StorageError) as err:
            log.warning("restic unlock on repository %s failed: %s", repository_id, err)
            return None
        finally:
            try:
                async with self.runtime.session_factory() as db:
                    await locks.release(db, op_id)
                    await db.commit()
            finally:
                if marked:
                    LOCKS.release(repository_id)
                self._unlock_holds.discard(op_id)
                self.kick(node_id)
        return op

    async def _unlock_if_free(self, op_id: UUID) -> None:
        op = await self._unlock(op_id)
        if op is not None:
            async with self.runtime.session_factory() as db:
                await audit.record(
                    db,
                    action="backup.stale_lock_removed",
                    target=f"repository:{op.repository_id}",
                    detail={"operation": str(op_id)},
                )
                await db.commit()

    async def _stale_lock_retry(self, op_id: UUID) -> None:
        """Specification, backup errors: a lock left by restic is removed only when no
        operation runs on that repository, then the backup is tried once more."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None:
                return
            ref = await self._ref(db, op)
            is_retry = op.retry_of is not None
            stack_id, requested_by = op.stack_id, op.requested_by
            kind = CopyKind(op.copy_kind or CopyKind.MANUAL.value)
            schedule_id = op.schedule_id
            queued_until = (op.params or {}).get("queue_deadline")
            destination_id = _destination_of(op)
        unlocked = None if is_retry else await self._unlock(op_id)
        # The retry keeps the original's queue deadline (a round's 60 minutes are counted from
        # the first request, not again from the retry): only the time left is passed.
        wait = datetime.fromisoformat(queued_until) - utcnow() if queued_until else None
        if unlocked is None or stack_id is None or (wait is not None and wait <= timedelta(0)):
            await self.runtime.backup_alerts.backup_failed(ref, "preflight_locked", False)
            return
        try:
            retry_id, _ = await self.request(
                stack_id,
                requested_by,
                kind=kind,
                schedule_id=schedule_id,
                retry_of=op_id,
                queue_deadline=wait,
                destination_id=destination_id,
            )
        except BackupRefusedError as err:
            log.warning("retry after the stale lock not queued: %s", err)
            await self.runtime.backup_alerts.backup_failed(ref, "preflight_locked", False)
            return
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(Operation.id == op_id)
                .values(
                    detail="the repository was locked by a stale lock; Ferryway removed it "
                    "and retried once"
                )
            )
            await audit.record(
                db,
                action="backup.stale_lock_removed",
                target=f"repository:{unlocked.repository_id}",
                detail={"operation": str(op_id), "retry": str(retry_id)},
            )
            await db.commit()

    # --- connection, resync, unknown outcomes -----------------------------------------------

    async def log_acks(self, node_id: UUID) -> dict[str, int]:
        """``Welcome.log_acks``: last stored seq of every recent backup of the node with
        stored lines, so the agent resends only the rest."""
        since = utcnow() - m.ORPHAN_SCAN_WINDOW
        async with read_session(self.runtime.session_factory) as db:
            rows = await db.execute(
                select(OperationLog.operation_id, func.max(OperationLog.seq))
                .join(Operation, Operation.id == OperationLog.operation_id)
                .where(
                    Operation.node_id == node_id,
                    Operation.type == m.TYPE_BACKUP,
                    or_(Operation.status.in_(m.ACTIVE), Operation.finished_at >= since),
                )
                .group_by(OperationLog.operation_id)
            )
            out = {str(op_id): int(seq) for op_id, seq in rows.all()}
        return out

    async def _to_unknown(self, op_ids: list[UUID], detail: str) -> None:
        if not op_ids:
            return
        now = utcnow()
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(
                    Operation.id.in_(op_ids),
                    Operation.status.in_(
                        (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                    ),
                )
                .values(status=OperationStatus.UNKNOWN.value, unknown_since=now, detail=detail)
            )
            await db.commit()
        for op_id in op_ids:
            self.progress.pop(op_id, None)

    async def on_disconnect(self, node_id: UUID) -> None:
        self._resynced.pop(node_id, None)
        async with self.runtime.session_factory() as db:
            ids = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.node_id == node_id,
                        Operation.type == m.TYPE_BACKUP,
                        Operation.status.in_(
                            (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                        ),
                    )
                )
            )
        await self._to_unknown(ids, "node_disconnected")

    async def _resync_entry(self, conn: Connection, op_id: UUID, entry: pb.JournalEntry) -> None:
        if entry.state == "finished" and entry.HasField("backup"):
            await self._apply_result(conn.node_id, op_id, entry.outcome, entry.detail, entry.backup)
        elif entry.state == "running":
            async with self.runtime.session_factory() as db:
                op = await self._own_op(db, conn, op_id)
                if op is None or op.status not in m.IN_FLIGHT:
                    return
                op.status = OperationStatus.RUNNING.value
                op.started_at = op.started_at or utcnow()
                op.unknown_since = None
                op.unknown_alerted_at = None  # a new unknown period alerts again
                cancel = op.cancel_requested_at is not None
                await db.commit()
            if cancel:
                await self._send_cancel(conn.node_id, op_id)

    async def on_resync(self, conn: Connection, msg: pb.Resync) -> None:
        """Close what the journal says; operations never accepted and absent from the
        journal go back to the queue; then pending cancels and the queue."""
        entries = {e.operation_id: e for e in msg.entries}
        for text, entry in entries.items():
            op_id = _uuid(text)
            if op_id is None or entry.type not in ("", m.TYPE_BACKUP):
                continue
            # One entry that cannot be applied never keeps the node's other work back.
            await contain.entry(
                self.runtime.channels,
                conn,
                f"resync entry of operation {op_id}",
                partial(self._resync_entry, conn, op_id, entry),
            )
        now = utcnow()
        async with self.runtime.session_factory() as db:
            stale = list(
                await db.scalars(
                    select(Operation)
                    .where(
                        Operation.node_id == conn.node_id,
                        Operation.type == m.TYPE_BACKUP,
                        Operation.status.in_(m.IN_FLIGHT),
                    )
                    .with_for_update()
                )
            )
            for op in stale:
                if str(op.id) in entries:
                    op.started_at = op.started_at or now  # in the journal: never resent
                    continue
                if op.started_at is None and self._admission_over(op, now):
                    # Never accepted, not in the journal and too late to be admitted now:
                    # the agent never ran it.
                    await self._requeue(db, op, now, "resent: the node had not received it")
                elif op.status != OperationStatus.UNKNOWN.value:
                    # Not accepted yet: the agent may still be admitting it (its journal
                    # entry is written after the Docker scan); the sweep decides later.
                    op.status = OperationStatus.UNKNOWN.value
                    op.unknown_since = op.unknown_since or now
                    op.detail = "not in the node's journal"
            await db.commit()
        self._resynced[conn.node_id] = conn.id
        self.kick(conn.node_id)

    @staticmethod
    def _admission_over(op: Operation, now: datetime) -> bool:
        """True once the agent can no longer be admitting the operation: it refuses one past
        the delivery deadline, and its admission ends within the Docker scan timeout."""
        return op.deadline_at is not None and now > op.deadline_at + m.ADMISSION_GRACE

    async def _requeue(self, db: AsyncSession, op: Operation, now: datetime, detail: str) -> None:
        """Back to the queue with the same id (the agent executes an id at most once)."""
        op.status = OperationStatus.PENDING.value
        op.sent_at = None
        op.unknown_since = None
        op.unknown_alerted_at = None  # a new unknown period alerts again
        op.detail = detail
        queue = (op.params or {}).get("queue_deadline")
        op.deadline_at = datetime.fromisoformat(queue) if queue else now
        await locks.release(db, op.id)
        await grants.end(db, op.id, GrantEndReason.CANCELLED, now)
        await self._set_step(db, op.id, "prepare", StepState.PENDING)

    async def recover(self) -> None:
        """At startup (specification, central start step 4): operations left sent or
        running become ``unknown`` and keep their locks; a preparation that was interrupted
        gives its locks back and stays queued."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status.in_(
                        (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                    ),
                )
                .values(
                    status=OperationStatus.UNKNOWN.value,
                    unknown_since=now,
                    detail="central_restarted",
                )
            )
            for op in await db.scalars(
                select(Operation).where(
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status == OperationStatus.PENDING.value,
                )
            ):
                await locks.release(db, op.id)
                await grants.end(db, op.id, GrantEndReason.CANCELLED, now)
                await self._set_step(db, op.id, "prepare", StepState.PENDING)
            # A crash between a final state and its lock release (metadata attempt, stale
            # lock removal) leaves locks on a final operation: nothing else frees them.
            self._meta_holds.clear()
            self._unlock_holds.clear()
            await self._release_final_locks(db)
            await db.commit()
        self._last_meta_retry = None

    # --- periodic work ----------------------------------------------------------------------

    async def sweep(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        async with read_session(self.runtime.session_factory) as db:
            active = list(
                await db.scalars(
                    select(Operation).where(
                        Operation.type == m.TYPE_BACKUP, Operation.status.in_(m.ACTIVE)
                    )
                )
            )
        silent: list[UUID] = []
        alerts: list[tuple[OperationRef, datetime]] = []
        nodes: set[UUID] = set()
        for op in active:
            conn = self._conn(op.node_id)
            if op.status in (OperationStatus.SENT.value, OperationStatus.RUNNING.value):
                quiet = conn is None or now - conn.last_frame_at > m.SILENCE
                undelivered = op.status == OperationStatus.SENT.value and op.deadline_at < now
                if quiet or undelivered:
                    silent.append(op.id)
            elif op.status == OperationStatus.PENDING.value:
                nodes.add(op.node_id)
        await self._to_unknown(silent, "node_silent")
        if await self._sweep_needed():
            alerts = await self._sweep_waiting(now, nodes)
        for ref, since in alerts:
            await self.runtime.backup_alerts.operation_unknown(ref, since)
        for node_id in nodes:
            self.kick(node_id)
        if self._last_meta_retry is None or now - self._last_meta_retry >= m.META_RETRY_EVERY:
            self._last_meta_retry = now
            self.spawn(self._meta_round())
        if self._last_purge is None or now - self._last_purge >= m.PURGE_EVERY:
            self._last_purge = now
            await self.purge(now)

    async def _sweep_needed(self) -> bool:
        """Something for :meth:`_sweep_waiting`; read first, so that an idle sweep never takes
        SQLite's write lock."""
        async with read_session(self.runtime.session_factory) as db:
            waiting = await db.scalar(
                select(Operation.id)
                .where(
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status.in_(
                        (OperationStatus.UNKNOWN.value, OperationStatus.PENDING.value)
                    ),
                )
                .limit(1)
            )
            if waiting is not None:
                return True
            left = await db.scalar(
                select(ResourceLock.id)
                .join(Operation, Operation.id == ResourceLock.operation_id)
                .where(Operation.status.in_(m.FINAL))
                .limit(1)
            )
        return left is not None

    async def _sweep_waiting(
        self, now: datetime, nodes: set[UUID]
    ) -> list[tuple[OperationRef, datetime]]:
        """Unknown backups the node never got are queued again (their node added to
        ``nodes``), expired ones skipped, locks left by finished ones freed; returns the
        unknown ones that need their alert."""
        alerts: list[tuple[OperationRef, datetime]] = []
        async with self.runtime.session_factory() as db:
            # Sent, never accepted, absent from the Resync of the node's current connection
            # and past the admission window: the agent never got it; send it again.
            for op in await db.scalars(
                select(Operation)
                .where(
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status == OperationStatus.UNKNOWN.value,
                    Operation.started_at.is_(None),
                    Operation.sent_at.is_not(None),
                )
                .with_for_update()
            ):
                if self._ready_conn(op.node_id) is not None and self._admission_over(op, now):
                    await self._requeue(db, op, now, "resent: the node had not received it")
                    nodes.add(op.node_id)
            for op in await db.scalars(
                select(Operation)
                .where(
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status == OperationStatus.UNKNOWN.value,
                    Operation.unknown_alerted_at.is_(None),
                    Operation.unknown_since <= now - m.UNKNOWN_ALERT_AFTER,
                )
                .with_for_update()
            ):
                op.unknown_alerted_at = now
                assert op.unknown_since is not None
                alerts.append((await self._ref(db, op), op.unknown_since))
            if await self.runtime.recovery_hold.held(db):
                # Stage 11 (Resolved 22): a backup queued in the restored catalog whose node
                # stays away is not left to go out after the confirmation, up to 12 h late.
                for op in await db.scalars(
                    select(Operation)
                    .where(
                        Operation.type == m.TYPE_BACKUP,
                        Operation.status == OperationStatus.PENDING.value,
                        Operation.parent_id.is_(None),
                    )
                    .with_for_update()
                ):
                    if await locks.held_by(db, op.id):
                        continue  # being prepared: the re-check before sending skips it
                    await self._finalize(
                        db, op, OperationStatus.SKIPPED, hold.REASON, detail=hold.MESSAGE, now=now
                    )
                    await self._audit_end(db, op)
            for op in await db.scalars(
                select(Operation)
                .where(
                    Operation.type == m.TYPE_BACKUP,
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.deadline_at <= now,
                )
                .with_for_update()  # a dispatch claiming one finishes first
            ):
                if await locks.held_by(db, op.id):
                    continue
                await self._finalize(
                    db,
                    op,
                    OperationStatus.SKIPPED,
                    "queue_expired",
                    detail="the node was not available to start it in time",
                    now=now,
                )
                await self._audit_end(db, op)
            await self._release_final_locks(db)
            await db.commit()
        return alerts

    async def _meta_round(self) -> None:
        """Every 10 minutes and at start: pending metadata snapshots, then the orphan scan.
        Both wait while the central is held after a recovery (stage 11, Resolved 22): they
        write to and lock the repositories the old central may still be pruning."""
        try:
            async with read_session(self.runtime.session_factory) as db:
                if await self.runtime.recovery_hold.held(db):
                    return
        except Exception as err:
            log.error("metadata retry round: hold not readable: %s", type(err).__name__)
            return
        try:
            await self.retry_metadata()
        except Exception as err:  # never on cancellation: the central is stopping
            log.error("metadata retry round failed: unexpected %s", type(err).__name__)
        await self.scan_orphans()

    async def retry_metadata(self) -> int:
        """Write the metadata snapshot of every copy still ``meta_pending``; returns how many
        succeeded."""
        async with self.runtime.session_factory() as db:
            pending = list(
                await db.execute(
                    select(BackupCopy.id, BackupCopy.operation_id).where(
                        BackupCopy.status == CopyStatus.META_PENDING.value
                    )
                )
            )
        done = 0
        for copy_id, op_id in pending:
            try:  # one copy's error never stops the others nor the orphan scan
                if await self._metadata(copy_id, op_id):
                    done += 1
            except Exception as err:
                log.error(
                    "metadata retry of copy %s failed: unexpected %s", copy_id, type(err).__name__
                )
        return done

    async def scan_orphans(self, now: datetime | None = None) -> int:
        """Snapshots without a catalogue copy, in repositories written in the last 7 days
        (B4). Every snapshot is listed; known are the data and metadata snapshot ids of the
        repository's copies. A data snapshot of a finished operation with no copy gets its
        copy row (metadata follows), and so does an image a migration exported; a metadata
        snapshot of a copy still ``meta_pending`` is the central's own write in flight.
        Anything else (other tags, none, a second data snapshot of an operation, a metadata
        snapshot nobody recorded) raises the "unknown copy" alert once. Returns the number of
        copies added.

        The repositories are those of recent copies and of recent operations that write
        snapshots (backups, a migration's copies and image exports): a first copy whose
        result had no snapshot id (agent warning ``copy_outcome_unknown``) has no
        copy row yet."""
        now = now or utcnow()
        since = now - m.ORPHAN_SCAN_WINDOW
        async with self.runtime.session_factory() as db:
            repos = set(
                await db.scalars(
                    select(BackupCopy.repository_id)
                    .where(BackupCopy.created_at >= since)
                    .distinct()
                )
            )
            repos.update(
                r
                for r in await db.scalars(
                    select(Operation.repository_id)
                    .where(
                        Operation.type == m.TYPE_BACKUP,
                        Operation.repository_id.is_not(None),
                        Operation.created_at >= since,
                    )
                    .distinct()
                )
                if r is not None
            )
            migrated = {
                migration_copies.repository_of(op)
                for op in await db.scalars(
                    select(Operation).where(
                        Operation.type.in_(migration_copies.SNAPSHOT_TYPES),
                        Operation.created_at >= since,
                    )
                )
            } - {None}
            if migrated:  # named in the parameters: one deleted since is left out
                repos.update(
                    await db.scalars(select(Repository.id).where(Repository.id.in_(migrated)))
                )
        added = 0
        for repository_id in sorted(repos):
            if LOCKS.in_maintenance(repository_id):
                continue  # the central writes there: its snapshots have no row yet
            try:
                # Every snapshot, whatever its tags: a node may add snapshots with other
                # tags, none, or fw-kind=meta (specification: an unknown copy raises an alert).
                snaps = await self.runtime.backup_storage.restic(repository_id).snapshots([])
            except (ResticError, StorageError) as err:
                log.info("orphan scan of repository %s skipped: %s", repository_id, err)
                continue
            async with self.runtime.session_factory() as db:
                known: set[str] = set()
                for data_id, meta_id in await db.execute(
                    select(BackupCopy.data_snapshot_id, BackupCopy.meta_snapshot_id).where(
                        BackupCopy.repository_id == repository_id
                    )
                ):
                    known.add(data_id)
                    if meta_id:
                        known.add(meta_id)
            for snap in snaps:
                snapshot_id = str(snap.get("id", ""))
                if snapshot_id in known:
                    continue  # a copy's data or metadata snapshot (its operation may be purged)
                verdict = await self.adopt_orphan(repository_id, snap, now)
                if verdict == ORPHAN_UNKNOWN:
                    tags = [t for t in snap.get("tags") or [] if isinstance(t, str)]
                    tag = next((t[6:] for t in tags if t.startswith("fw-op=")), "")
                    await self._alert_unknown_copy(repository_id, snap, tag)
                elif verdict == ORPHAN_ADOPTED:
                    added += 1
        return added

    async def adopt_orphan(
        self, repository_id: UUID, snap: dict[str, Any], now: datetime | None = None
    ) -> str:
        """Classify one snapshot of ``repository_id`` that is not a known copy id (B4; stage 9
        calls it from its reconcile step): :data:`ORPHAN_ADOPTED` when it is the data
        snapshot of a finished backup of this repository with no copy (the copy row is
        recorded and its metadata snapshot follows), or a snapshot of a finished
        ``migration.copy`` or ``image.export`` (recorded as that migration's,
        :mod:`ferryway_central.migration.copies`), :data:`ORPHAN_PENDING` when it is the
        central's own metadata write in flight, a copy recorded meanwhile, or a
        snapshot of an operation still running, :data:`ORPHAN_HOT` when it is the first pass of
        a finished backup of this repository (read with the stack running: never a copy, the
        forget step removes it), and :data:`ORPHAN_UNKNOWN` otherwise (other tags,
        none, a second data snapshot of an operation, a host or stack that differ from the
        operation it names). Raises no alert."""
        now = now or utcnow()
        tags = [t for t in snap.get("tags") or [] if isinstance(t, str)]

        def tag_value(key: str) -> str:
            return next((t.split("=", 1)[1] for t in tags if t.startswith(key)), "")

        snapshot_id = str(snap.get("id", ""))
        op_id = _uuid(tag_value("fw-op="))
        kind = tag_value("fw-kind=")
        if not m.snapshot_id_ok(snapshot_id) or kind not in ("data", "meta", "image", "hot"):
            return ORPHAN_UNKNOWN
        async with self.runtime.session_factory() as db:
            copy_of_op = (
                await db.scalar(
                    select(BackupCopy)
                    .where(or_(BackupCopy.operation_id == op_id, BackupCopy.id == op_id))
                    .limit(1)
                )
                if op_id is not None
                else None
            )
            if copy_of_op is not None and snapshot_id in (
                copy_of_op.data_snapshot_id,
                copy_of_op.meta_snapshot_id,
            ):
                return ORPHAN_PENDING  # recorded since the list of known ids was read
            if kind == "meta":
                # The central's own write of a copy still meta_pending (in flight, or adopted
                # at the next attempt once its content is checked).
                if (
                    copy_of_op is None
                    or copy_of_op.status != CopyStatus.META_PENDING.value
                    or copy_of_op.repository_id != repository_id
                ):
                    return ORPHAN_UNKNOWN
                return ORPHAN_PENDING
            if copy_of_op is not None and kind == "data":
                # The operation's copy holds another data snapshot: a second one.
                return ORPHAN_UNKNOWN
            op = await db.get(Operation, op_id) if op_id is not None else None
            wanted, used = m.TYPE_BACKUP, op.repository_id if op is not None else None
            if op is not None and op.type in migration_copies.SNAPSHOT_TYPES:
                wanted = TYPE_COPY if kind == "data" else TYPE_IMAGE_EXPORT
                used = migration_copies.repository_of(op)
            elif kind == "image":
                return ORPHAN_UNKNOWN  # only a migration writes images
            ours = (
                op is not None
                and op.type == wanted
                and op.stack_id is not None
                and used == repository_id
                and str(snap.get("hostname", "")) == str(op.node_id)
                and tag_value("fw-stack=") == str(op.stack_id)
            )
            if op is None or not ours:
                # Unknown, or its host or stack differ from the operation it names.
                return ORPHAN_UNKNOWN
            assert op.stack_id is not None
            if op.status not in m.FINAL:
                # Still running or unknown: its result (or Resync) records the copy.
                return ORPHAN_PENDING
            if kind == "hot":
                return ORPHAN_HOT
            # Locked like the result handler does (a late result of a final operation records
            # its copy too), then checked again: the copy may have been recorded meanwhile.
            op = await db.get(Operation, op.id, with_for_update=True, populate_existing=True)
            if op is None or op.status not in m.FINAL:
                return ORPHAN_PENDING
            recorded = await db.scalar(
                select(BackupCopy.id)
                .where(
                    or_(
                        BackupCopy.operation_id == op.id,
                        and_(
                            BackupCopy.repository_id == repository_id,
                            BackupCopy.data_snapshot_id == snapshot_id,
                        ),
                    )
                )
                .limit(1)
            )
            if recorded is not None:
                return ORPHAN_PENDING
            if op.stack_id is None:
                return ORPHAN_UNKNOWN
            if op.type == TYPE_COPY:
                copy = migration_copies.data_copy(op, repository_id, snapshot_id, now, listed=snap)
            elif op.type == TYPE_IMAGE_EXPORT:
                copy = migration_copies.image_copy(op, repository_id, snapshot_id, now)
            else:
                copy = self._orphan_backup(op, repository_id, snap, now)
            try:
                async with db.begin_nested():
                    db.add(copy)
                    await db.flush()
            except IntegrityError:
                # Recorded meanwhile (unique repository and snapshot): nothing to add.
                return ORPHAN_PENDING
            is_backup = op.type == m.TYPE_BACKUP
            await db.commit()
            if copy.status == CopyStatus.META_PENDING.value:
                # Only a backup has the metadata step to end.
                self.spawn(self._metadata(copy.id, op.id if is_backup else None))
        return ORPHAN_ADOPTED

    @staticmethod
    def _orphan_backup(
        op: Operation, repository_id: UUID, snap: dict[str, Any], now: datetime
    ) -> BackupCopy:
        summary = snap.get("summary") or {}
        result = op.result or {}
        params = op.params or {}
        downtime = result.get("downtime_ms")
        unreadable = result.get("unreadable_count")
        return BackupCopy(
            stack_id=op.stack_id,
            repository_id=repository_id,
            operation_id=op.id,
            node_id=op.node_id,
            kind=op.copy_kind or CopyKind.MANUAL.value,
            data_snapshot_id=str(snap.get("id", "")),
            snapshot_time=m.parse_time(str(snap.get("time", ""))) or now,
            size_bytes=int(summary.get("total_bytes_processed") or 0),
            data_added_bytes=int(summary.get("data_added") or 0),
            file_count=int(summary.get("total_files_processed") or 0),
            # restic exit 3: some files could not be read. A result that arrives later
            # corrects these values.
            complete=result.get("restic_exit_code") != 3,
            unreadable_count=unreadable if isinstance(unreadable, int) else 0,
            definition_version_id=_uuid(str(params.get("definition_version_id") or "")),
            downtime_ms=downtime if isinstance(downtime, int) else None,
            status=CopyStatus.META_PENDING.value,
            created_at=now,
            definition_only=bool(params.get("definition_only")),
            restore_id=op.restore_id,
            migration_id=op.migration_id,
        )

    async def purge(self, now: datetime | None = None) -> int:
        """Final backup operations older than the retention, with their steps and logs
        (copies stay: their operation link becomes null). The backups of a migration go with it
        (:meth:`ferryway_central.migration.service.MigrationService.purge`)."""
        now = now or utcnow()
        cutoff = now - m.RETENTION
        async with self.runtime.session_factory() as db:
            ids = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.type == m.TYPE_BACKUP,
                        Operation.migration_id.is_(None),
                        Operation.status.in_(m.FINAL),
                        Operation.finished_at < cutoff,
                    )
                )
            )
            if ids:
                await db.execute(delete(OperationLog).where(OperationLog.operation_id.in_(ids)))
                await db.execute(delete(OperationStep).where(OperationStep.operation_id.in_(ids)))
                await db.execute(
                    update(BackupCopy)
                    .where(BackupCopy.operation_id.in_(ids))
                    .values(operation_id=None)
                )
                await db.execute(delete(Operation).where(Operation.id.in_(ids)))
                await audit.record(
                    db, action="maintenance.purge_operations", detail={"operations": len(ids)}
                )
            await db.commit()
        return len(ids)
