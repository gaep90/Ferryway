"""Life cycle of the restore's child operations on the agent channel (design points 1-4).

A child is an :class:`~ferryway_central.db.models.Operation` of one of
:data:`.model.CHILD_TYPES`, with its own id, delivery deadline, result and log, so the stage 6
rules apply to it unchanged:

- ``pending`` -> (dispatch) ``sent`` -> ``OperationAccepted`` -> ``running`` -> result.
- A child of a started restore (``parent_id`` set) is sent only while its parent is
  ``running`` and holds the lock of the child's node; it takes no lock itself. A preflight
  check (``restore_id`` set, no parent) takes its own locks: the node, exclusive, and the
  repository, shared, for the types that read it.
- Re-checks before sending (point 3): the parent is running and not cancelled; the node is
  active and connected (its Resync processed). The stack may be ``missing`` and its node
  revoked: mode 3 exists for a lost node.
- Reading children get a stage 5 ``read`` grant in the transaction that marks them ``sent``
  (point 4), ended by their final state.
- ``BUSY`` requeues after 30 s (a child without a parent fails with ``node_busy`` after 30
  minutes of it); ``UNKNOWN_TYPE`` fails with ``agent_outdated``;
  ``DUPLICATE`` makes the outcome unknown until the Resync tells it.
- Channel closed, no frame for 90 s, or central restart while ``sent``/``running``:
  ``unknown``. The node's Resync closes it with the journaled result; a child never accepted
  and absent from the journal past the admission window goes back to ``pending``. The stop of
  a remnant (point 31) that was accepted and is absent from it lost its outcome: it fails once
  unknown for an hour, or it would block every later stop of that remnant.
- Every stored result is acknowledged (``BackupResultAck``), so the agent stops resending it.

The repository password is derived for the frame only and never stored.
"""

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.backup import locks
from ferryway_central.channel import contain
from ferryway_central.channel.protocol import clean_text
from ferryway_central.channel.registry import Connection, ConnectionClosedError
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Node, NodeStatus, Operation, OperationStatus
from ferryway_central.db.models_destinations import GrantEndReason, GrantMode, Repository
from ferryway_central.db.models_operations import LockMode, LockResource, OperationLog
from ferryway_central.destinations import grants as data_grants
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.inventory.plain import plain
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.recovery import hold
from ferryway_central.restores import model as m

log = logging.getLogger(__name__)

OPEN = (OperationStatus.PENDING.value, OperationStatus.SENT.value, OperationStatus.RUNNING.value)
ACTIVE = (*OPEN, OperationStatus.UNKNOWN.value)
IN_FLIGHT = (
    OperationStatus.SENT.value,
    OperationStatus.RUNNING.value,
    OperationStatus.UNKNOWN.value,
)
FINAL = (
    OperationStatus.SUCCEEDED.value,
    OperationStatus.FAILED.value,
    OperationStatus.CANCELLED.value,
    OperationStatus.SKIPPED.value,
)
_LEVELS = {
    pb.LOG_LEVEL_DEBUG: "debug",
    pb.LOG_LEVEL_INFO: "info",
    pb.LOG_LEVEL_WARN: "warn",
    pb.LOG_LEVEL_ERROR: "error",
}
_TYPED = {
    m.TYPE_VOLUME_CREATE: "restore_volume_create",
    m.TYPE_NETWORK_CREATE: "restore_network_create",
    m.TYPE_DATA: "restore_data",
    m.TYPE_DATA_CHECK: "restore_data_check",
    m.TYPE_IMAGES_CHECK: "restore_images_check",
    m.TYPE_STACK_RECREATE: "restore_stack_recreate",
    m.TYPE_STACK_CHECK: "restore_stack_check",
    m.TYPE_STACK_STOP: "stack_stop",
    m.TYPE_STACK_START: "stack_start",
}


def _uuid(text: str) -> UUID | None:
    try:
        return UUID(text)
    except ValueError:
        return None


_ABSENT = "journal_absent_at"
"""Child parameter: when a Resync of the node last did not know the child."""


def _outcome_lost(op: Operation, now: datetime) -> bool:
    """A remnant's stop unknown for an hour that the node's journal, read since, does not hold."""
    absent = (op.params or {}).get(_ABSENT)
    return bool(
        (op.params or {}).get("remnant_claim")
        and absent
        and op.unknown_since is not None
        and op.unknown_since <= now - m.REMNANT_RETRY
        and datetime.fromisoformat(absent) >= op.unknown_since
    )


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def child_timeout(op: Operation) -> timedelta:
    base = m.TIMEOUTS.get(op.type, timedelta(minutes=10))
    params = op.params or {}
    if op.type == m.TYPE_STACK_START:
        base += timedelta(seconds=int(params.get("health_timeout_s") or 300))
    elif params.get("timeout_s"):
        base = timedelta(seconds=int(params["timeout_s"]))
    return base


def failure_code(result: dict[str, Any] | None) -> str:
    """The typed failure of a stored child result, as a short code (``none`` on success)."""
    if not result:
        return "unknown"
    raw = str(result.get("failure") or "")
    for prefix in (
        "RESTORE_FAILURE_",
        "STACK_FAILURE_",
        "MIGRATION_FAILURE_",
        "AGENT_UPDATE_FAILURE_",
    ):
        raw = raw.removeprefix(prefix)
    return raw.lower() or "unspecified"


def summarize(msg: pb.OperationResult) -> dict[str, Any]:
    """Safe summary of a child result: the typed result as a dict (names, paths, counts and
    codes only: these messages carry no secret, no file content and no Compose output)."""
    out: dict[str, Any] = {
        "outcome": pb.OperationOutcome.Name(msg.outcome).removeprefix("OPERATION_OUTCOME_").lower(),
        "detail": clean_text(msg.detail, 256),
        "from_agent": True,
    }
    which = msg.WhichOneof("typed_result")
    if which is not None:
        out.update(plain(getattr(msg, which)))
    return out


class ChildLifecycle:
    """Mixin of :class:`~ferryway_central.restores.service.RestoreService` and of the phase 2
    :class:`~ferryway_central.migration.service.MigrationService` (needs ``runtime``,
    ``spawn``, ``build_frame``, ``child_final``, ``child_accepted``).

    Ownership: the restore's children are the operations of :data:`.model.CHILD_TYPES` with
    no ``migration_id``; a migration's are the operations of its own type set with one (it
    reuses the restore's agent types). Every query and frame check goes through
    :meth:`_scope` and :meth:`_mine`, so the two services never handle each other's
    children. ``owner`` passed to :meth:`child_final` is the restore or migration id."""

    runtime: Any
    child_types: frozenset[str] = m.CHILD_TYPES
    owned_by_migration: bool = False
    progress: dict[UUID, dict[str, Any]]
    _child_ids: set[UUID]
    _resynced: dict[UUID, UUID]
    _log_last: dict[UUID, int]

    def spawn(self, coro: Any) -> asyncio.Task[Any]:  # pragma: no cover - service
        raise NotImplementedError

    async def build_frame(self, db: AsyncSession, op: Operation) -> pb.Operation | None:
        raise NotImplementedError  # pragma: no cover - service

    def child_final(self, op_id: UUID, parent_id: UUID | None, restore_id: UUID | None) -> None:
        raise NotImplementedError  # pragma: no cover - service

    async def child_accepted(self, op_id: UUID) -> None:
        raise NotImplementedError  # pragma: no cover - service

    # --- ownership ----------------------------------------------------------------------

    def _scope(self) -> ColumnElement[bool]:
        """SQL condition of this service's children."""
        owner = (
            Operation.migration_id.is_not(None)
            if self.owned_by_migration
            else Operation.migration_id.is_(None)
        )
        return and_(Operation.type.in_(self.child_types), owner)

    def _mine(self, op: Operation) -> bool:
        return op.type in self.child_types and (op.migration_id is not None) == (
            self.owned_by_migration
        )

    def _owner(self, op: Operation) -> UUID | None:
        """The restore or migration the child belongs to."""
        return op.migration_id if self.owned_by_migration else op.restore_id

    def summarize_result(self, msg: pb.OperationResult) -> dict[str, Any]:
        """The stored summary of a child's result (:func:`summarize`)."""
        return summarize(msg)

    def grant_mode(self, op: Operation) -> GrantMode | None:
        """The stage 5 grant a child needs when it is sent (None: no repository)."""
        return GrantMode.READ if op.type in m.READING_TYPES else None

    async def owns(self, op_id: UUID) -> bool:
        """True when ``op_id`` is a child of this service (frames are routed here)."""
        if op_id in self._child_ids:
            return True
        # Asked for every frame of an agent: a read that never queues at SQLite's write gate (a
        # busy gate would otherwise fail the frame with "database is locked", seen under load).
        async with read_session(self.runtime.session_factory) as db:
            row = (
                await db.execute(
                    select(Operation.type, Operation.migration_id).where(Operation.id == op_id)
                )
            ).first()
        if (
            row is not None
            and row[0] in self.child_types
            and ((row[1] is not None) == self.owned_by_migration)
        ):
            self._child_ids.add(op_id)
            return True
        return False

    def ready_conn(self, node_id: UUID) -> Connection | None:
        conn: Connection | None = self.runtime.channels.get(node_id)
        if conn is None or self._resynced.get(node_id) != conn.id:
            return None
        return conn

    # --- creation and dispatch ------------------------------------------------------------

    async def create_child(
        self,
        db: AsyncSession,
        *,
        type_: str,
        node_id: UUID,
        stack_id: UUID | None,
        restore_id: UUID | None,
        parent_id: UUID | None,
        requested_by: str,
        params: dict[str, Any],
        now: datetime,
        migration_id: UUID | None = None,
    ) -> Operation:
        """A pending child (flushes; the caller commits, then calls :meth:`kick_child`).
        ``params`` are safe: names and ids, never a secret or definition text."""
        op = Operation(
            type=type_,
            node_id=node_id,
            stack_id=stack_id,
            status=OperationStatus.PENDING.value,
            requested_by=requested_by,
            params={"queue_deadline": (now + m.DELIVERY).isoformat(), **params},
            deadline_at=now + m.DELIVERY,
            created_at=now,
            parent_id=parent_id,
            restore_id=restore_id,
            migration_id=migration_id,
        )
        db.add(op)
        await db.flush()
        self._child_ids.add(op.id)
        return op

    def kick_child(self, op_id: UUID) -> None:
        self.spawn(self.dispatch(op_id))

    async def _child_problem(self, db: AsyncSession, op: Operation) -> tuple[str, bool] | None:
        """(reason, final) when the child cannot be sent now; final=False: wait."""
        if op.cancel_requested_at is not None:
            return "cancelled", True
        if await hold.inherited(self.runtime.recovery_hold, db, op.created_at):
            # Stage 11: queued in the restored catalog; the old central asked for it.
            return "central_restarted", True
        if op.parent_id is not None:
            parent = await db.get(Operation, op.parent_id)
            if parent is None or parent.status != OperationStatus.RUNNING.value:
                return "parent_not_running", True
            if (
                parent.cancel_requested_at is not None
                and op.type != m.TYPE_STACK_START
                and not (op.params or {}).get("rollback")
            ):
                return "cancelled", True  # a start and the rollback's stop always go out
            held = await locks.held_by(db, parent.id)
            if not any(
                lk.resource_type == LockResource.NODE.value and lk.resource_id == op.node_id
                for lk in held
            ):
                return "parent_lock", False
        node = await db.get(Node, op.node_id)
        if node is None or node.deleted_at is not None or node.status != NodeStatus.ACTIVE.value:
            return "node_revoked", True
        if self.ready_conn(op.node_id) is None:
            return "node_not_connected", False
        return None

    async def dispatch(self, op_id: UUID) -> None:
        """Send a pending child when its rules allow it (else it waits for the sweep)."""
        keys = self.runtime.keys
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
            if op is None or op.status != OperationStatus.PENDING.value or keys is None:
                return
            retry_at = (op.params or {}).get("retry_at")
            if retry_at and datetime.fromisoformat(retry_at) > now:
                return
            problem = await self._child_problem(db, op)
            if problem is not None:
                reason, final = problem
                queue = (op.params or {}).get("queue_deadline")
                expired = queue is not None and datetime.fromisoformat(queue) < now
                if final or (expired and reason == "node_not_connected"):
                    status = (
                        OperationStatus.CANCELLED
                        if reason == "cancelled"
                        else OperationStatus.FAILED
                    )
                    await self.finalize_child(db, op, status, reason, now)
                    parent_id, restore_id = op.parent_id, self._owner(op)
                    await db.commit()
                    self.child_final(op_id, parent_id, restore_id)
                return
            grant_mode = self.grant_mode(op)
            if op.parent_id is None:
                wanted = [(LockResource.NODE, op.node_id, LockMode.EXCLUSIVE)]
                repo_id = (op.params or {}).get("repository_id")
                if grant_mode is not None and repo_id:
                    wanted.append((LockResource.REPOSITORY, UUID(repo_id), LockMode.SHARED))
                created = op.created_at  # read before the rollback expires the row
                # No repository row lock here: the read grant below is created and committed
                # under the stage 5 guard in this transaction (backup.locks.try_acquire).
                if not await locks.try_acquire(db, op.id, wanted, lock_rows=False):
                    await db.rollback()
                    if created < now - m.PREFLIGHT_VALID:
                        await self._expire_check(op_id, now)
                    return
            frame = await self.build_frame(db, op)
            if frame is None:
                await self.finalize_child(db, op, OperationStatus.FAILED, "plan_invalid", now)
                parent_id, restore_id = op.parent_id, self._owner(op)
                await db.commit()
                self.child_final(op_id, parent_id, restore_id)
                return
            delivery = now + m.DELIVERY
            node_id = op.node_id  # read before a rollback expires the row
            refused: str | None = None
            if grant_mode is not None:
                repo = await db.get(Repository, UUID(str((op.params or {})["repository_id"])))
                try:
                    if repo is None:
                        raise DestinationError("no repository", code="repository_not_ready")
                    async with data_grants.granting(repo.id):
                        op.deadline_at = delivery
                        await data_grants.create(
                            db,
                            operation=op,
                            repository=repo,
                            mode=grant_mode,
                            now=now,
                            expires_at=delivery + child_timeout(op) + m.GRANT_MARGIN,
                        )
                        await self._mark_sent(db, op, now, delivery)
                        await db.commit()
                except DestinationError as err:
                    refused = err.code
                    await db.rollback()
            else:
                await self._mark_sent(db, op, now, delivery)
                await db.commit()
        if refused is not None:
            async with self.runtime.session_factory() as db:
                op = await db.get(Operation, op_id, with_for_update=True)
                if op is not None and op.status == OperationStatus.PENDING.value:
                    await self.finalize_child(db, op, OperationStatus.FAILED, refused, utcnow())
                    parent_id, restore_id = op.parent_id, self._owner(op)
                    await db.commit()
                    self.child_final(op_id, parent_id, restore_id)
            return
        frame.deadline_unix_ms = _ms(delivery)
        frame_type = frame.type
        conn = self.ready_conn(node_id)
        try:
            if conn is None:
                raise ConnectionClosedError
            await conn.send(pb.Frame(operation=frame))
        except ConnectionClosedError:
            await self.to_unknown([op_id], "node_disconnected")
        del frame
        log.info("child %s (%s) sent to node %s", op_id, frame_type, node_id)

    @staticmethod
    async def _mark_sent(
        db: AsyncSession, op: Operation, now: datetime, delivery: datetime
    ) -> None:
        op.status = OperationStatus.SENT.value
        op.sent_at = now
        op.deadline_at = delivery
        op.params = {**(op.params or {}), "retry_at": None}

    async def finalize_child(
        self,
        db: AsyncSession,
        op: Operation,
        status: OperationStatus,
        reason: str | None,
        now: datetime,
        *,
        grant_reason: GrantEndReason = GrantEndReason.FINISHED,
    ) -> None:
        """Final state without an agent result (caller commits)."""
        op.status = status.value
        op.finished_at = now
        op.failure_reason = None if status == OperationStatus.SUCCEEDED else reason
        op.unknown_since = None
        if op.result is None:
            op.result = {"outcome": status.value, "failure": reason or "none"}
        await locks.release(db, op.id)
        await data_grants.end_for_operation(
            db,
            op.id,
            GrantEndReason.CANCELLED if status == OperationStatus.CANCELLED else grant_reason,
            now,
        )
        self.progress.pop(op.id, None)

    async def to_unknown(self, op_ids: list[UUID], detail: str) -> None:
        if not op_ids:
            return
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(
                    Operation.id.in_(op_ids),
                    Operation.status.in_(
                        (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                    ),
                )
                .values(status=OperationStatus.UNKNOWN.value, unknown_since=utcnow(), detail=detail)
                .execution_options(synchronize_session=False)
            )
            await db.commit()

    async def cancel_child(self, op_id: UUID) -> None:
        """Ask for a cancel: a pending child is cancelled at once, a sent or running one gets
        a ``Cancel`` frame (the agent decides; a start goes on to the end)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True)
            if op is None or op.status in FINAL:
                return
            op.cancel_requested_at = op.cancel_requested_at or now
            if op.status == OperationStatus.PENDING.value:
                await self.finalize_child(db, op, OperationStatus.CANCELLED, "cancelled", now)
                parent_id, restore_id = op.parent_id, self._owner(op)
                await db.commit()
                self.child_final(op_id, parent_id, restore_id)
                return
            node_id = op.node_id
            await db.commit()
        conn = self.runtime.channels.get(node_id)
        if conn is not None:
            with contextlib.suppress(ConnectionClosedError):
                await conn.send(pb.Frame(cancel=pb.Cancel(operation_id=str(op_id))))

    # --- frames ---------------------------------------------------------------------------

    async def _own(self, db: AsyncSession, node_id: UUID, op_id: UUID) -> Operation | None:
        op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
        if op is None or not self._mine(op) or op.node_id != node_id:
            return None
        return op

    @staticmethod
    def _revive(op: Operation, now: datetime) -> None:
        if op.status in (OperationStatus.SENT.value, OperationStatus.UNKNOWN.value):
            op.status = OperationStatus.RUNNING.value
            op.started_at = op.started_at or now
            op.unknown_since = None
            op.unknown_alerted_at = None

    async def on_accepted(self, conn: Connection, op_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            op = await self._own(db, conn.node_id, op_id)
            if op is None or op.status not in IN_FLIGHT:
                return
            self._revive(op, utcnow())
            cancel = op.cancel_requested_at is not None
            await db.commit()
        await self.child_accepted(op_id)
        if cancel:
            with contextlib.suppress(ConnectionClosedError):
                await conn.send(pb.Frame(cancel=pb.Cancel(operation_id=str(op_id))))

    async def on_rejected(self, conn: Connection, msg: pb.OperationRejected) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await self._own(db, conn.node_id, op_id)
            if op is None or op.status not in (
                OperationStatus.SENT.value,
                OperationStatus.UNKNOWN.value,
            ):
                return
            if msg.reason == pb.REJECT_REASON_DUPLICATE:
                op.status = OperationStatus.UNKNOWN.value
                op.unknown_since = op.unknown_since or now
                op.started_at = op.started_at or now
                op.detail = "duplicate"
                if (op.params or {}).get(_ABSENT):
                    # Sent again because the node's journal did not hold it, yet the node had
                    # run it: its outcome is lost.
                    op.params = {**(op.params or {}), _ABSENT: now.isoformat()}
                await db.commit()
                return
            busy_since = (op.params or {}).get("busy_since") or now.isoformat()
            busy_over = (
                op.parent_id is None and now - datetime.fromisoformat(busy_since) >= m.BUSY_LIMIT
            )
            if msg.reason == pb.REJECT_REASON_BUSY and not busy_over:
                op.status = OperationStatus.PENDING.value
                op.sent_at = None
                op.params = {
                    **(op.params or {}),
                    "busy_since": busy_since,
                    "retry_at": (now + m.BUSY_RETRY).isoformat(),
                    "queue_deadline": self._queue_until(op, now + m.BUSY_RETRY + m.DELIVERY),
                }
                await data_grants.end_for_operation(db, op.id, GrantEndReason.CANCELLED, now)
                await db.commit()
                return
            if msg.reason == pb.REJECT_REASON_BUSY:
                op.sent_at = None  # nothing ran
            code = {
                pb.REJECT_REASON_BUSY: "node_busy",
                pb.REJECT_REASON_UNKNOWN_TYPE: "agent_outdated",
                pb.REJECT_REASON_EXPIRED: "expired",
                pb.REJECT_REASON_INVALID: "invalid",
            }.get(msg.reason, "rejected")
            op.detail = clean_text(msg.detail, 256)
            await self.finalize_child(db, op, OperationStatus.FAILED, code, now)
            op.result = {"outcome": "failed", "failure": code, "rejected": True}
            parent_id, restore_id = op.parent_id, self._owner(op)
            await db.commit()
        self.child_final(op_id, parent_id, restore_id)

    async def on_progress(self, conn: Connection, msg: pb.Progress) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None or not await self.owns(op_id):
            return
        async with self.runtime.session_factory() as db:
            op = await self._own(db, conn.node_id, op_id)
            if op is None or op.status in FINAL:
                return
            was = op.status
            self._revive(op, utcnow())
            await db.commit()
        if was != OperationStatus.RUNNING.value:
            await self.child_accepted(op_id)
        self.progress[op_id] = {
            "step": clean_text(msg.step, 32),
            "percent": max(-1, min(100, msg.percent)),
            "at": utcnow().isoformat(),
        }

    async def on_logs(self, conn: Connection, msg: pb.LogLines) -> None:
        """Store the lines that continue the stored sequence and acknowledge (stage 6 rule)."""
        op_id = _uuid(msg.operation_id)
        if op_id is None or not await self.owns(op_id):
            return
        async with self.runtime.session_factory() as db:
            op = await self._own(db, conn.node_id, op_id)
            if op is None:
                return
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
            keys = self.runtime.keys
            repo_id = (op.params or {}).get("repository_id")
            password = (
                keys.repository_password(UUID(str(repo_id)))
                if keys is not None and repo_id
                else None
            )
            for line in sorted(msg.lines, key=lambda x: x.seq):
                if line.seq <= last:
                    continue
                if line.seq != last + 1:
                    break
                last = line.seq
                if line.seq > m.MAX_LOG_LINES + 1:
                    continue
                text = clean_text(line.text, m.MAX_LOG_TEXT)
                if password and password in line.text:
                    text = "[line withheld: it contained a secret]"
                db.add(
                    OperationLog(
                        operation_id=op_id,
                        seq=line.seq,
                        at=datetime.fromtimestamp(line.at_unix_ms / 1000, tz=utcnow().tzinfo)
                        if line.at_unix_ms > 0
                        else utcnow(),
                        level=_LEVELS.get(line.level, "info"),
                        text=text,
                    )
                )
            await db.commit()
        self._log_last[op_id] = last
        if last > 0:
            with contextlib.suppress(ConnectionClosedError):
                await conn.send(pb.Frame(log_ack=pb.LogAck(operation_id=str(op_id), seq=last)))

    async def on_result(self, conn: Connection, msg: pb.OperationResult) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        if await self.apply_result(conn.node_id, op_id, msg):
            with contextlib.suppress(ConnectionClosedError):
                await conn.send(
                    pb.Frame(backup_result_ack=pb.BackupResultAck(operation_id=str(op_id)))
                )

    async def apply_result(self, node_id: UUID, op_id: UUID, msg: pb.OperationResult) -> bool:
        """Store a child's result once; True when the agent may forget it."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True, populate_existing=True)
            if op is None:
                return True
            if not self._mine(op) or op.node_id != node_id:
                return False
            if op.result is not None and op.result.get("from_agent"):
                return True
            summary = self.summarize_result(msg)
            was = op.status
            if op.status in FINAL:
                # Late: the child was closed meanwhile (admin close); kept for the record.
                op.result = {**summary, "late": True}
                await db.commit()
                return True
            if msg.outcome == pb.OPERATION_OUTCOME_SUCCEEDED:
                status = OperationStatus.SUCCEEDED
            elif msg.outcome == pb.OPERATION_OUTCOME_CANCELLED:
                status = OperationStatus.CANCELLED
            else:
                status = OperationStatus.FAILED
            code = failure_code(summary)
            reason = None
            if status != OperationStatus.SUCCEEDED:
                reason = code if code not in ("none", "unspecified") else "failed"
                if msg.outcome == pb.OPERATION_OUTCOME_TIMED_OUT:
                    reason = "timed_out"
            op.detail = clean_text(msg.detail, 512) or op.detail
            op.result = summary
            op.started_at = op.started_at or now
            await self.finalize_child(db, op, status, reason, now)
            op.result = summary
            parent_id, restore_id = op.parent_id, self._owner(op)
            # An agent result means the agent ran the operation, even when its "accepted"
            # frame was lost with an earlier connection.
            ran_unaccepted = op.type == m.TYPE_DATA and was != OperationStatus.RUNNING.value
            await db.commit()
        if ran_unaccepted:
            await self.child_accepted(op_id)
        self._log_last.pop(op_id, None)
        self.child_final(op_id, parent_id, restore_id)
        return True

    async def on_disconnect(self, node_id: UUID) -> None:
        self._resynced.pop(node_id, None)
        async with self.runtime.session_factory() as db:
            ids = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.node_id == node_id,
                        self._scope(),
                        Operation.status.in_(
                            (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                        ),
                    )
                )
            )
        await self.to_unknown(ids, "node_disconnected")

    async def _resync_entry(self, conn: Connection, op_id: UUID, entry: pb.JournalEntry) -> None:
        if entry.HasField("stack_hold"):
            await self.on_hold_state(conn.node_id, entry.stack_hold)
        if entry.state == "finished" and entry.HasField("restore_result"):
            result = pb.OperationResult()
            result.CopyFrom(entry.restore_result)
            result.operation_id = str(op_id)
            if await self.apply_result(conn.node_id, op_id, result):
                with contextlib.suppress(ConnectionClosedError):
                    await conn.send(
                        pb.Frame(
                            backup_result_ack=pb.BackupResultAck(operation_id=entry.operation_id)
                        )
                    )
        elif entry.state == "running":
            async with self.runtime.session_factory() as db:
                op = await self._own(db, conn.node_id, op_id)
                if op is not None and op.status in IN_FLIGHT:
                    self._revive(op, utcnow())
                    await db.commit()

    async def on_resync(self, conn: Connection, msg: pb.Resync) -> None:
        """Close what the journal says; children never accepted and absent from it go back
        to the queue; hold states go to :meth:`on_hold_state`."""
        entries = {e.operation_id: e for e in msg.entries}
        for text, entry in entries.items():
            op_id = _uuid(text)
            if op_id is None or (entry.type and entry.type not in self.child_types):
                continue
            # One entry that cannot be applied never keeps the node's other work back. The
            # restore and the migration service read the same entries: each its own retry.
            owner = "migration" if self.owned_by_migration else "restore"
            await contain.entry(
                self.runtime.channels,
                conn,
                f"resync entry of operation {op_id} ({owner})",
                partial(self._resync_entry, conn, op_id, entry),
            )
        now = utcnow()
        requeued: list[UUID] = []
        async with self.runtime.session_factory() as db:
            for op in await db.scalars(
                select(Operation)
                .where(
                    Operation.node_id == conn.node_id,
                    self._scope(),
                    Operation.status.in_(IN_FLIGHT),
                )
                .with_for_update()
            ):
                if str(op.id) in entries:
                    op.started_at = op.started_at or now
                    if (op.params or {}).get(_ABSENT):
                        op.params = {**(op.params or {}), _ABSENT: None}
                    continue
                if op.started_at is None and self._admission_over(op, now):
                    await self.requeue(db, op, now)
                    requeued.append(op.id)
                    continue
                if op.status != OperationStatus.UNKNOWN.value:
                    op.status = OperationStatus.UNKNOWN.value
                    op.unknown_since = op.unknown_since or now
                op.detail = "not in the node's journal"
                op.params = {**(op.params or {}), _ABSENT: now.isoformat()}
            await db.commit()
        self._resynced[conn.node_id] = conn.id
        for op_id in requeued:
            self.kick_child(op_id)

    async def on_hold_state(self, node_id: UUID, state: pb.StackHoldState) -> None:
        """A hold reported by the agent (released by itself, or found running)."""

    @staticmethod
    def _queue_until(op: Operation, until: datetime) -> str:
        """The new queue deadline: never earlier than the one the child was made with."""
        text = (op.params or {}).get("queue_deadline")
        return max(until, datetime.fromisoformat(text) if text else until).isoformat()

    @staticmethod
    def _admission_over(op: Operation, now: datetime) -> bool:
        return op.deadline_at is not None and now > op.deadline_at + m.ADMISSION_GRACE

    async def requeue(self, db: AsyncSession, op: Operation, now: datetime) -> None:
        """Back to pending with the same id (the agent executes an id at most once)."""
        op.status = OperationStatus.PENDING.value
        op.sent_at = None
        op.unknown_since = None
        op.detail = "resent: the node had not received it"
        op.params = {
            **(op.params or {}),
            "queue_deadline": self._queue_until(op, now + m.DELIVERY),
            "busy_since": None,
            _ABSENT: now.isoformat(),
        }
        op.deadline_at = now + m.DELIVERY
        if op.parent_id is None:
            await locks.release(db, op.id)
        await data_grants.end_for_operation(db, op.id, GrantEndReason.CANCELLED, now)

    async def log_acks(self, node_id: UUID) -> dict[str, int]:
        """``Welcome.log_acks`` for the node's recent children."""
        since = utcnow() - timedelta(days=7)
        async with read_session(self.runtime.session_factory) as db:
            rows = await db.execute(
                select(OperationLog.operation_id, func.max(OperationLog.seq))
                .join(Operation, Operation.id == OperationLog.operation_id)
                .where(
                    Operation.node_id == node_id,
                    self._scope(),
                    or_(Operation.status.in_(ACTIVE), Operation.finished_at >= since),
                )
                .group_by(OperationLog.operation_id)
            )
            return {str(op_id): int(seq) for op_id, seq in rows.all()}

    async def recover_children(self) -> None:
        """At startup: children left sent or running become unknown (``central_restarted``);
        preflight children waiting with locks give them back."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(
                    self._scope(),
                    Operation.status.in_(
                        (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                    ),
                )
                .values(
                    status=OperationStatus.UNKNOWN.value,
                    unknown_since=now,
                    detail="central_restarted",
                )
                .execution_options(synchronize_session=False)
            )
            for op in await db.scalars(
                select(Operation).where(
                    self._scope(),
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.parent_id.is_(None),
                )
            ):
                await locks.release(db, op.id)
            await db.commit()

    async def sweep_children(self, now: datetime) -> list[tuple[Operation, datetime]]:
        """Silent or undelivered children become unknown; unsent ones are dispatched again;
        returns the children whose unknown outcome needs its alert."""
        async with read_session(self.runtime.session_factory) as db:
            active = list(
                await db.scalars(
                    select(Operation).where(self._scope(), Operation.status.in_(ACTIVE))
                )
            )
        silent: list[UUID] = []
        pending: list[UUID] = []
        for op in active:
            conn = self.runtime.channels.get(op.node_id)
            if op.status in (OperationStatus.SENT.value, OperationStatus.RUNNING.value):
                quiet = conn is None or now - conn.last_frame_at > m.SILENCE
                undelivered = op.status == OperationStatus.SENT.value and op.deadline_at < now
                if quiet or undelivered:
                    silent.append(op.id)
            elif op.status == OperationStatus.PENDING.value:
                pending.append(op.id)
        await self.to_unknown(silent, "node_silent")
        alerts: list[tuple[Operation, datetime]] = []
        if await self._any_unknown_child():
            alerts = await self._sweep_unknown(now, pending)
        for op_id in pending:
            await self.dispatch(op_id)
        return alerts

    async def _any_unknown_child(self) -> bool:
        """Read first: an idle sweep never takes SQLite's write lock."""
        async with read_session(self.runtime.session_factory) as db:
            found = await db.scalar(
                select(Operation.id)
                .where(self._scope(), Operation.status == OperationStatus.UNKNOWN.value)
                .limit(1)
            )
        return found is not None

    async def _sweep_unknown(
        self, now: datetime, pending: list[UUID]
    ) -> list[tuple[Operation, datetime]]:
        """Unknown children the node never got are queued again (added to ``pending``), stops of
        remnants whose outcome is lost fail; returns those whose unknown outcome needs its
        alert."""
        alerts: list[tuple[Operation, datetime]] = []
        lost: list[tuple[UUID, UUID | None, UUID | None]] = []
        async with self.runtime.session_factory() as db:
            for op in await db.scalars(
                select(Operation)
                .where(
                    self._scope(),
                    Operation.status == OperationStatus.UNKNOWN.value,
                    Operation.started_at.is_(None),
                    Operation.sent_at.is_not(None),
                )
                .with_for_update()
            ):
                if self.ready_conn(op.node_id) is not None and self._admission_over(op, now):
                    await self.requeue(db, op, now)
                    pending.append(op.id)
            for op in await db.scalars(
                select(Operation)
                .where(
                    self._scope(),
                    Operation.type == m.TYPE_STACK_STOP,
                    Operation.parent_id.is_(None),
                    Operation.status == OperationStatus.UNKNOWN.value,
                    Operation.unknown_since <= now - m.REMNANT_RETRY,
                )
                .with_for_update()
            ):
                if _outcome_lost(op, now):
                    await self.finalize_child(db, op, OperationStatus.FAILED, m.OUTCOME_LOST, now)
                    lost.append((op.id, op.parent_id, self._owner(op)))
            for op in await db.scalars(
                select(Operation)
                .where(
                    self._scope(),
                    Operation.status == OperationStatus.UNKNOWN.value,
                    Operation.unknown_alerted_at.is_(None),
                    Operation.unknown_since <= now - m.UNKNOWN_ALERT_AFTER,
                )
                .with_for_update()
            ):
                op.unknown_alerted_at = now
                assert op.unknown_since is not None
                alerts.append((op, op.unknown_since))
            await db.commit()
        for op_id, parent_id, restore_id in lost:
            self.child_final(op_id, parent_id, restore_id)
        return alerts

    async def _expire_check(self, op_id: UUID, now: datetime) -> None:
        """A check whose node stayed busy for 30 minutes ends (the plan offers "check
        again")."""
        async with self.runtime.session_factory() as db:
            late = await db.get(Operation, op_id, with_for_update=True)
            if late is None or late.status != OperationStatus.PENDING.value:
                return
            await self.finalize_child(db, late, OperationStatus.FAILED, "node_busy", now)
            parent_id, restore_id = late.parent_id, self._owner(late)
            await db.commit()
        self.child_final(op_id, parent_id, restore_id)

    async def close_child(
        self,
        op_id: UUID,
        closed_by: str,
        confirm: Any = None,
        *,
        restore_id: UUID | None = None,
    ) -> tuple[UUID | None, UUID | None]:
        """An administrator closes an ``unknown`` child as failed; returns (parent, restore).
        With ``restore_id``, only a child of that restore. ``confirm(db)`` runs in the closing
        transaction once the close is certain (the API spends the step-up code and audits
        there)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True)
            if (
                op is None
                or not self._mine(op)
                or (restore_id is not None and self._owner(op) != restore_id)
            ):
                raise LookupError("not_found")
            if op.status != OperationStatus.UNKNOWN.value:
                raise ValueError("not_unknown")
            op.closed_by = closed_by
            op.result = {"outcome": "failed", "failure": "closed_by_admin"}
            await self.finalize_child(
                db,
                op,
                OperationStatus.FAILED,
                "closed_by_admin",
                now,
                grant_reason=GrantEndReason.REVOKED,
            )
            parent_id, restore_id = op.parent_id, self._owner(op)
            if confirm is not None:
                await confirm(db)
            await db.commit()
        self.child_final(op_id, parent_id, restore_id)
        return parent_id, restore_id
