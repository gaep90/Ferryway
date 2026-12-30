"""Fast reads on the agent channel: requests, frames from the agent, deadlines.

Flow (stage 4 design, "Protocol additions"): ``Operation`` -> ``OperationAccepted`` ->
(``Inventory`` frames with ``operation_id``) -> ``OperationResult``. ``BUSY`` (the agent runs
two fast reads already) is retried with the same operation id every :data:`BUSY_RETRY` until
the deadline (the agent records an id as seen only when it accepts it). An agent from stage 3
answers ``UNKNOWN_TYPE``: the operation fails with ``agent_outdated``.

Every frame is checked against the database: an operation id must belong to an open operation
of the sending node, and a definition answer must be for the stack that operation asked about.

State changes: ``pending`` -> ``sent`` -> ``running`` -> ``succeeded`` / ``failed``. Past the
deadline -> ``failed`` (``timed_out``). Node disconnected while sent or running -> ``unknown``
(fast reads have no journal on the agent, so the state stays unknown). Open operations found
at startup -> ``unknown`` (``central_restarted``).

Unsolicited inventories (empty ``operation_id``, sent after every connection and every 10
minutes) are applied like requested ones. After an inventory, definition reads are requested
for the stacks :mod:`ferryway_central.inventory.apply` names.
"""

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from ferryway_central import audit, settings_store
from ferryway_central.channel.registry import Connection, ConnectionClosedError
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Node,
    NodeStatus,
    Operation,
    OperationStatus,
    Stack,
    StackKind,
)
from ferryway_central.definitions import process
from ferryway_central.inventory import apply as inventory_apply
from ferryway_central.inventory.assembly import Assembler
from ferryway_central.inventory.plain import InventoryError
from ferryway_central.operations import store
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

BUSY_RETRY = timedelta(seconds=5)
SWEEP_EVERY = timedelta(seconds=5)
SYSTEM = audit.SYSTEM


class OperationRefusedError(Exception):
    """A request that cannot be sent; ``code`` and ``status`` for the API."""

    def __init__(self, message: str, *, code: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _uuid(text: str) -> UUID | None:
    try:
        return UUID(text)
    except ValueError:
        return None


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


class Dispatcher:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.assembler = Assembler()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._inventory_done: dict[UUID, str] = {}
        """Requested inventories applied, by operation id (until their result arrives)."""
        self._read_create = asyncio.Lock()
        """Serialises "is a read open for this stack? else create one" (at most one per stack)."""
        self._closing = False
        """Set by :meth:`close`: nothing new starts (see :meth:`spawn`)."""

    # --- tasks ----------------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        if self._closing:
            # The central is stopping: a task started after close() would outlive the
            # database engine (see BackupService.spawn). The next start recovers.
            coro.close()
            return asyncio.ensure_future(asyncio.sleep(0))
        wrapped = self._guard(coro)
        task = asyncio.ensure_future(wrapped)
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():  # cancelled before its first step: nothing awaited them
                wrapped.close()
                coro.close()

        task.add_done_callback(done)
        return task

    async def _guard(self, coro: Coroutine[Any, Any, Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("operation task failed")

    async def idle(self, timeout: float = 5.0) -> None:
        """Wait for the running tasks (tests)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._tasks and asyncio.get_running_loop().time() < deadline:
            await asyncio.wait(set(self._tasks), timeout=0.05)

    async def close(self) -> None:
        self._closing = True
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # --- startup and periodic checks -----------------------------------------------------

    async def recover(self) -> int:
        """Open fast reads left by a previous run become ``unknown`` (long operations:
        :meth:`ferryway_central.backup.service.BackupService.recover`)."""
        async with self.runtime.session_factory() as db:
            result = await db.execute(
                update(Operation)
                .where(Operation.status.in_(store.OPEN), Operation.type.in_(store.FAST_TYPES))
                .values(
                    status=OperationStatus.UNKNOWN.value,
                    finished_at=utcnow(),
                    detail="central_restarted",
                )
            )
            await db.commit()
        return int(getattr(result, "rowcount", 0) or 0)

    async def sweep(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        for node_id, _inventory_id, op_id in self.assembler.expire(now):
            log.warning("node %s: incomplete inventory dropped", node_id)
            op = _uuid(op_id) if op_id else None
            if op is not None:
                await store.finish(
                    self.runtime, op, node_id, OperationStatus.FAILED, "inventory_incomplete"
                )
        async with read_session(self.runtime.session_factory) as db:
            late = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.status.in_(store.OPEN),
                        Operation.type.in_(store.FAST_TYPES),
                        Operation.deadline_at <= now,
                    )
                )
            )
        for late_id in late:
            await store.finish(self.runtime, late_id, None, OperationStatus.FAILED, "timed_out")
            self._inventory_done.pop(late_id, None)

    async def run(self, every: timedelta = SWEEP_EVERY) -> None:
        while True:
            await asyncio.sleep(every.total_seconds())
            try:
                await self.sweep()
            except Exception:
                log.exception("operation sweep failed")

    # --- requests -------------------------------------------------------------------------

    async def _live_node(self, node_id: UUID) -> Node:
        async with read_session(self.runtime.session_factory) as db:
            node = await db.get(Node, node_id)
        if node is None or node.deleted_at is not None:
            raise OperationRefusedError("node not found", code="not_found", status=404)
        if node.status != NodeStatus.ACTIVE.value:
            raise OperationRefusedError("the node is revoked", code="node_revoked")
        return node

    async def request_inventory(self, node_id: UUID, requested_by: str) -> UUID:
        """Ask the node for an inventory now; returns the operation id."""
        await self._live_node(node_id)
        if self.runtime.channels.get(node_id) is None:
            raise OperationRefusedError(
                "the node is not connected; check that its agent runs", code="node_not_connected"
            )
        async with self.runtime.session_factory() as db:
            op = await store.create(
                db,
                node_id=node_id,
                type_=store.TYPE_INVENTORY,
                requested_by=requested_by,
                now=utcnow(),
            )
            await db.commit()
        self.spawn(self.send(op.id))
        return op.id

    async def request_definition_read(
        self, stack_id: UUID, requested_by: str, *, signature: str | None = None
    ) -> tuple[UUID, bool]:
        """Ask for a definition read of the stack: (operation id, created). At most one read
        per stack is open: when one is, its id is returned with ``created`` False."""
        async with read_session(self.runtime.session_factory) as db:
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.deleted_at is not None:
                raise OperationRefusedError("stack not found", code="not_found", status=404)
            node_id = stack.node_id
            key = stack.key
        await self._live_node(node_id)
        if self.runtime.channels.get(node_id) is None:
            raise OperationRefusedError(
                "the node is not connected; check that its agent runs", code="node_not_connected"
            )
        async with self._read_create, self.runtime.session_factory() as db:
            existing = await store.open_read(db, stack_id)
            if existing is not None:
                return existing.id, False
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.status != "present":
                raise OperationRefusedError(
                    "the stack is missing from its node", code="stack_missing"
                )
            if signature is None:
                signature = await inventory_apply.current_signature(db, stack)
            params: dict[str, Any] = {
                "stack_key": key,
                "read_compose_files": None,
                "signature": signature,
            }
            now = utcnow()
            op = await store.create(
                db,
                node_id=node_id,
                type_=store.TYPE_DEFINITION_READ,
                requested_by=requested_by,
                stack_id=stack_id,
                params=params,
                now=now,
            )
            # Reset to 0 by a successful read (store.save_definition): the inventory backs
            # off after repeated failures (inventory.apply).
            stack.definition_attempt_at = now
            stack.definition_attempt_signature = signature
            stack.definition_failed_reads = (stack.definition_failed_reads or 0) + 1
            await db.commit()
        self.spawn(self._prepare_read(op.id))
        return op.id, True

    async def _prepare_read(self, op_id: UUID) -> None:
        """Match the stack with Portainer (outside any transaction), decide whether the agent
        reads the Compose files, then send."""
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
            stack = await db.get(Stack, op.stack_id) if op and op.stack_id else None
            if op is None or stack is None:
                log.info("definition read %s not sent: its operation or stack is gone", op_id)
                return
            stack_id, kind = stack.id, stack.kind
            params = dict(op.params or {})
        matched = False
        if kind != StackKind.CONTAINER.value:
            if self.runtime.portainer is not None:
                try:
                    matched = await self.runtime.portainer.match_stack(stack_id)
                except Exception:
                    log.exception("Portainer matching of stack %s failed", stack_id)
                    async with self.runtime.session_factory() as db:
                        current = await db.get(Stack, stack_id)
                        matched = current is not None and current.portainer_stack_id is not None
            params["read_compose_files"] = not matched
        else:
            params["read_compose_files"] = False
        if not await store.transition(
            self.runtime, op_id, None, OperationStatus.PENDING, from_=("pending",), params=params
        ):
            log.info("definition read %s of stack %s not sent: no longer pending", op_id, stack_id)
            return
        await self.send(op_id)

    async def send(self, op_id: UUID) -> None:
        """Send a pending operation to its node."""
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
        if op is None or op.status != OperationStatus.PENDING.value:
            log.info(
                "operation %s not sent: %s", op_id, "gone" if op is None else f"status {op.status}"
            )
            return
        conn = self.runtime.channels.get(op.node_id)
        if conn is None:
            await store.finish(
                self.runtime, op_id, op.node_id, OperationStatus.FAILED, "node_not_connected"
            )
            return
        frame = pb.Operation(
            operation_id=str(op.id), type=op.type, deadline_unix_ms=_ms(op.deadline_at)
        )
        params = op.params or {}
        if op.type == store.TYPE_INVENTORY:
            frame.inventory.SetInParent()
        else:
            frame.read_definition.stack_key = str(params.get("stack_key", ""))
            frame.read_definition.read_compose_files = bool(params.get("read_compose_files"))
        if not await store.transition(
            self.runtime, op_id, op.node_id, OperationStatus.SENT, from_=("pending",)
        ):
            return
        try:
            await conn.send(pb.Frame(operation=frame))
        except ConnectionClosedError:
            await store.finish(
                self.runtime, op_id, op.node_id, OperationStatus.UNKNOWN, "node_disconnected"
            )

    async def _retry_busy(self, op_id: UUID, node_id: UUID) -> None:
        await asyncio.sleep(BUSY_RETRY.total_seconds())
        if await store.transition(
            self.runtime, op_id, node_id, OperationStatus.PENDING, from_=("sent",)
        ):
            await self.send(op_id)

    # --- frames from agents ---------------------------------------------------------------

    async def _long(self, op_id: UUID | None) -> bool:
        """True when the frame is about a backup (handled by the backup service)."""
        backups = self.runtime.backups
        return op_id is not None and backups is not None and await backups.owns(op_id)

    async def _restore(self, op_id: UUID | None) -> bool:
        """True when the frame is about a restore child (stage 10)."""
        restores = self.runtime.restores
        return op_id is not None and restores is not None and await restores.owns(op_id)

    async def _migration(self, op_id: UUID | None) -> bool:
        """True when the frame is about a migration child (phase 2)."""
        migrations = self.runtime.migrations
        return op_id is not None and migrations is not None and await migrations.owns(op_id)

    async def _test(self, op_id: UUID | None) -> bool:
        """True when the frame is about a restore test (phase 3)."""
        tests = self.runtime.restore_tests
        return op_id is not None and tests is not None and await tests.owns(op_id)

    async def _update(self, op_id: UUID | None) -> bool:
        """True when the frame is about an agent update (phase 3)."""
        updates = self.runtime.agent_updates
        return op_id is not None and updates is not None and await updates.owns(op_id)

    async def on_accepted(self, conn: Connection, msg: pb.OperationAccepted) -> None:
        op_id = _uuid(msg.operation_id)
        if self.runtime.restore_tests is not None and await self._test(op_id):
            assert op_id is not None
            await self.runtime.restore_tests.on_accepted(conn, op_id)
            return
        if self.runtime.agent_updates is not None and await self._update(op_id):
            assert op_id is not None
            await self.runtime.agent_updates.on_accepted(conn, op_id)
            return
        if self.runtime.migrations is not None and await self._migration(op_id):
            assert op_id is not None
            await self.runtime.migrations.on_accepted(conn, op_id)
            return
        if op_id is not None and self.runtime.restores is not None and await self._restore(op_id):
            await self.runtime.restores.on_accepted(conn, op_id)
            return
        if op_id is not None and self.runtime.backups is not None and await self._long(op_id):
            await self.runtime.backups.on_accepted(conn, op_id)
            return
        if op_id is not None:
            await store.transition(
                self.runtime, op_id, conn.node_id, OperationStatus.RUNNING, from_=("sent",)
            )

    async def on_rejected(self, conn: Connection, msg: pb.OperationRejected) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        if self.runtime.backups is not None and await self._long(op_id):
            await self.runtime.backups.on_rejected(conn, msg)
            return
        if self.runtime.restores is not None and await self._restore(op_id):
            await self.runtime.restores.on_rejected(conn, msg)
            return
        if self.runtime.migrations is not None and await self._migration(op_id):
            await self.runtime.migrations.on_rejected(conn, msg)
            return
        if self.runtime.restore_tests is not None and await self._test(op_id):
            await self.runtime.restore_tests.on_rejected(conn, msg)
            return
        if self.runtime.agent_updates is not None and await self._update(op_id):
            await self.runtime.agent_updates.on_rejected(conn, msg)
            return
        reason = msg.reason
        if reason == pb.REJECT_REASON_BUSY:
            self.spawn(self._retry_busy(op_id, conn.node_id))
            return
        codes = {
            pb.REJECT_REASON_UNKNOWN_TYPE: "agent_outdated",
            pb.REJECT_REASON_EXPIRED: "expired",
            pb.REJECT_REASON_DUPLICATE: "duplicate",
            pb.REJECT_REASON_INVALID: "invalid",
        }
        await store.finish(
            self.runtime,
            op_id,
            conn.node_id,
            OperationStatus.FAILED,
            codes.get(reason, "rejected"),
        )

    async def on_inventory(self, conn: Connection, chunk: pb.Inventory) -> None:
        now = utcnow()
        try:
            assembled = self.assembler.add(conn.node_id, chunk, now)
        except InventoryError as err:
            log.warning("node %s sent an invalid inventory: %s", conn.node_name, err)
            op = _uuid(chunk.operation_id) if chunk.operation_id else None
            if op is not None:
                await store.finish(
                    self.runtime, op, conn.node_id, OperationStatus.FAILED, "inventory_invalid"
                )
            return
        if assembled is None:
            return
        op_id = _uuid(assembled.operation_id) if assembled.operation_id else None
        try:
            async with self.runtime.session_factory() as db:
                extra = await settings_store.get(db, settings_store.DATABASE_IMAGES_EXTRA)
                result = await inventory_apply.apply(
                    db, assembled, now, extra_database_images=extra
                )
                await db.commit()
        except Exception:
            # Never let one bad inventory end the channel (the agent would reconnect into the
            # same error); the statement values are hidden from the message (hide_parameters).
            log.exception("inventory of node %s could not be stored", conn.node_name)
            if op_id is not None:
                await store.finish(
                    self.runtime, op_id, conn.node_id, OperationStatus.FAILED, "inventory_failed"
                )
            return
        log.info(
            "inventory of node %s: %d stacks, %d missing",
            conn.node_name,
            result.stacks_seen,
            result.stacks_missing,
        )
        if op_id is not None:
            async with self.runtime.session_factory() as db:
                row = await db.get(Operation, op_id)
            if (
                row is not None
                and row.node_id == conn.node_id
                and row.type == store.TYPE_INVENTORY
                and row.status in store.OPEN
            ):
                self._inventory_done[op_id] = assembled.inventory_id
        for read in result.reads:
            self.spawn(self._scheduled_read(read))
        if self.runtime.restores is not None:  # stage 10: remnants found running
            for claim_id in result.remnants_running:
                self.spawn(self.runtime.restores.stop_remnant(claim_id))

    async def _scheduled_read(self, read: inventory_apply.ReadRequest) -> None:
        try:
            await self.request_definition_read(read.stack_id, SYSTEM, signature=read.signature)
        except OperationRefusedError as err:
            log.info("definition read of stack %s not requested: %s", read.stack_id, err.code)

    async def on_result(self, conn: Connection, msg: pb.OperationResult) -> None:
        op_id = _uuid(msg.operation_id)
        if op_id is None:
            return
        if self.runtime.backups is not None and await self._long(op_id):
            await self.runtime.backups.on_result(conn, msg)
            return
        if self.runtime.restores is not None and await self._restore(op_id):
            await self.runtime.restores.on_result(conn, msg)
            return
        if self.runtime.migrations is not None and await self._migration(op_id):
            await self.runtime.migrations.on_result(conn, msg)
            return
        if self.runtime.restore_tests is not None and await self._test(op_id):
            await self.runtime.restore_tests.on_result(conn, msg)
            return
        if self.runtime.agent_updates is not None and await self._update(op_id):
            await self.runtime.agent_updates.on_result(conn, msg)
            return
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
        if op is None or op.node_id != conn.node_id or op.status not in store.OPEN:
            log.debug("node %s: result for an unknown or finished operation", conn.node_name)
            return
        if op.type == store.TYPE_INVENTORY:
            applied = self._inventory_done.get(op_id)
            if msg.outcome != pb.OPERATION_OUTCOME_SUCCEEDED:
                await store.finish(
                    self.runtime,
                    op_id,
                    conn.node_id,
                    OperationStatus.FAILED,
                    process._failure_detail(msg.outcome, msg.detail),
                )
            elif applied is None or (
                msg.WhichOneof("typed_result") == "inventory"
                and msg.inventory.inventory_id != applied
            ):
                await store.finish(
                    self.runtime,
                    op_id,
                    conn.node_id,
                    OperationStatus.FAILED,
                    "inventory_incomplete",
                )
            else:
                await store.finish(
                    self.runtime, op_id, conn.node_id, OperationStatus.SUCCEEDED, None
                )
            # Only now: a result handled again after an error needs it.
            self._inventory_done.pop(op_id, None)
            return
        if op.type == store.TYPE_DEFINITION_READ:
            result = msg.definition if msg.WhichOneof("typed_result") == "definition" else None
            # Portainer may be called: never inside the channel's receive loop.
            self.spawn(
                process.apply_result(
                    self.runtime, op_id, conn.node_id, msg.outcome, msg.detail, result
                )
            )

    async def outcome_unknown(self, node_id: UUID, op_id: UUID) -> None:
        """The result of ``op_id`` arrived but could not be stored, again and again
        (:mod:`ferryway_central.channel.contain`): the operation becomes ``unknown`` instead of
        running for ever. The agent keeps the result of a long operation, so the node's next
        Resync closes it with the real outcome, or an administrator does; locks and grant stay
        with it, as for every unknown outcome. A fast read has no journal: it ends here."""
        now = utcnow()
        fast = Operation.type.in_(store.FAST_TYPES)
        unknown = {"status": OperationStatus.UNKNOWN.value, "detail": "result_not_stored"}
        async with self.runtime.session_factory() as db:
            for which, at in (
                (fast, {"finished_at": now}),
                (~fast, {"unknown_since": now}),
            ):
                await db.execute(
                    update(Operation)
                    .where(
                        Operation.id == op_id,
                        Operation.node_id == node_id,
                        which,
                        Operation.status.in_(
                            (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                        ),
                    )
                    .values(**unknown, **at)
                )
            await db.commit()

    async def on_disconnect(self, node_id: UUID, before: datetime | None = None) -> None:
        """The node's connection closed (or was replaced by a newer one, registered at
        ``before``): its sent or running operations end as unknown, since the agent drops
        them with the connection."""
        at = before or utcnow()
        self.assembler.forget_node(node_id)
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(
                    Operation.node_id == node_id,
                    Operation.type.in_(store.FAST_TYPES),
                    Operation.created_at <= at,
                    Operation.status.in_(
                        (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                    ),
                )
                .values(
                    status=OperationStatus.UNKNOWN.value,
                    finished_at=utcnow(),
                    detail="node_disconnected",
                )
            )
            await db.commit()
