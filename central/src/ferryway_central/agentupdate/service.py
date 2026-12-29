"""Agent updates, central side (docs/dev/phase3-agent-update-design.md).

An agent older than the central is asked to replace itself: one agent operation,
``agent.update``, exclusive on the node, with the life cycle of a restore's standalone child
(:class:`~ferryway_central.restores.children.ChildLifecycle`). Its result comes from the agent
that is left, the new one or the old one again, so the node stays locked all along.

Nothing is stored beside the operations: what a node's update is doing, or why it failed, is
read from the last ``agent.update`` of the node for this version and image. One node at a time;
a new agent that does not work on one node stops the automatic updates of the others.
"""

import asyncio
import contextlib
import logging
import re
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

import ferryway_central
from ferryway_central import alerts, audit, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Node, NodeStatus, Operation, OperationStatus
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_maintenance import MaintenancePass, PassState
from ferryway_central.db.models_operations import (
    LockResource,
    OperationLog,
    OperationStep,
    ResourceLock,
)
from ferryway_central.notify.events import EventId
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restores.children import FINAL, ChildLifecycle
from ferryway_central.restores.model import TYPE_AGENT_UPDATE
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

log = logging.getLogger(__name__)

SWEEP_EVERY = timedelta(seconds=10)
RETRY_AFTER = timedelta(minutes=15)
IMAGE_RETRY_AFTER = timedelta(hours=1)
LOST_AFTER = timedelta(hours=1)
LOST_AT_LAST = timedelta(hours=25)
HISTORY = timedelta(days=180)
OPEN_PASS = (PassState.WAITING_FOR_ROUNDS.value, PassState.RUNNING.value)

# States of a node (None: nothing to update).
BY_HAND = "by_hand"
"""The agent does not know the operation (0.2.0 and older)."""
WAITING = "waiting"
UPDATING = "updating"
FAILED = "failed"

WRONG_VERSION = "wrong_version"
"""The new agent works, but the image holds another version than the central's."""
CAME_BACK = "came_back"
"""Reported done, then the old agent was back: the new one did not hold."""
LOST = "outcome_lost"
IMAGE = "image"
OFF = "automatic_off"
"""Alert only: the automatic updates are switched off."""
STOPPERS = frozenset(
    {"not_started", "not_connected", "same_image", WRONG_VERSION, CAME_BACK, "timed_out"}
)
"""What would go wrong on the other nodes too: the automatic updates stop."""
NODE_ONLY = frozenset({"other_repository", "own_container", "state", "docker"})
"""Of that node: the others go on."""
PASSING = frozenset(
    {
        "stack_held",
        "interrupted",
        "cancelled",
        "node_busy",
        "node_not_connected",
        "node_revoked",
        "central_restarted",
        "expired",
        LOST,
    }
)
"""Tried again by itself after a while."""
REASONS = STOPPERS | NODE_ONLY | PASSING | {IMAGE, "not_begun", BY_HAND, OFF}
OTHER = "not_begun"
"""Any other code: the update never reached the replacement."""

_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(\+.*)?")


def parse_version(text: str | None) -> tuple[int, int, int, int, str] | None:
    """Sort key of a release number; None for a development build (0.0.0) or other text."""
    m = _VERSION.fullmatch(text or "")
    if m is None:
        return None
    numbers = int(m[1]), int(m[2]), int(m[3])
    # A pre-release comes before its release.
    return None if numbers == (0, 0, 0) else (*numbers, 0 if m[4] else 1, m[4] or "")


def is_older(agent: str | None, central: str) -> bool:
    a, c = parse_version(agent), parse_version(central)
    return a is not None and c is not None and a < c


@dataclass(frozen=True)
class UpdateState:
    state: str
    reason: str | None = None
    retry_at: datetime | None = None


class AgentUpdateService(ChildLifecycle):
    child_types = frozenset({TYPE_AGENT_UPDATE})

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.progress: dict[UUID, dict[str, Any]] = {}
        self._child_ids: set[UUID] = set()
        self._resynced: dict[UUID, UUID] = {}
        self._log_last: dict[UUID, int] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._last_purge: datetime | None = None
        self._closing = False
        self.starting = asyncio.Lock()
        """Held from "is one open?" to the commit of the new one: one update at a time."""

    @property
    def version(self) -> str:
        return ferryway_central.__version__

    # --- tasks ------------------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        if self._closing:
            coro.close()  # the sweep of the next start resumes
            return asyncio.ensure_future(asyncio.sleep(0))

        async def guard() -> None:
            try:
                await coro
            except Exception:
                log.exception("agent update task failed")

        task = asyncio.ensure_future(guard())
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            coro.close()  # never started when cancelled at once; else a no-op

        task.add_done_callback(done)
        return task

    async def close(self) -> None:
        self._closing = True
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=10.0)
        for task in list(self._tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def run(self, every: timedelta = SWEEP_EVERY) -> None:
        while not self._closing:
            await asyncio.sleep(every.total_seconds())
            await asyncio.wait({self.spawn(self.sweep())})

    async def recover(self) -> None:
        await self.recover_children()

    # --- the operation ----------------------------------------------------------------------

    async def child_accepted(self, op_id: UUID) -> None:
        return None

    def child_final(self, op_id: UUID, parent_id: UUID | None, restore_id: UUID | None) -> None:
        self.spawn(self._settle(op_id))

    async def build_frame(self, db: AsyncSession, op: Operation) -> pb.Operation | None:
        frame = pb.Operation(operation_id=str(op.id), type=op.type)
        frame.agent_update.CopyFrom(pb.AgentUpdateParams(image=str((op.params or {})["image"])))
        return frame

    async def _settle(self, op_id: UUID) -> None:
        """The agent says the new container runs; the version it connected with decides."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id, with_for_update=True)
            node = await db.get(Node, op.node_id) if op is not None else None
            if op is None or node is None or op.status != OperationStatus.SUCCEEDED.value:
                return
            if is_older(node.agent_version, str((op.params or {}).get("version"))):
                op.status, op.failure_reason = OperationStatus.FAILED.value, WRONG_VERSION
                await db.commit()

    # --- state of the nodes -----------------------------------------------------------------

    async def states(self, db: AsyncSession, nodes: list[Node]) -> dict[UUID, UpdateState]:
        """The nodes whose agent is older than the central, with what their update is doing."""
        old = [
            n
            for n in nodes
            if n.status == NodeStatus.ACTIVE.value
            and n.deleted_at is None
            and is_older(n.agent_version, self.version)
        ]
        if not old:
            return {}
        image = await settings_store.get(db, settings_store.AGENT_IMAGE)
        last: dict[UUID, Operation] = {}
        for op in await db.scalars(
            select(Operation)
            .where(self._scope(), Operation.node_id.in_([n.id for n in old]))
            .order_by(Operation.created_at, Operation.id)
        ):
            params = op.params or {}
            if op.status not in FINAL or (params.get("version"), params.get("image")) == (
                self.version,
                image,
            ):
                last[op.node_id] = op
        return {n.id: self._state(n, last.get(n.id)) for n in old}

    def _state(self, node: Node, op: Operation | None) -> UpdateState:
        if op is not None and op.status not in FINAL:
            return UpdateState(UPDATING)
        if TYPE_AGENT_UPDATE not in (node.agent_operation_types or []):
            return UpdateState(BY_HAND)
        if op is None:
            return UpdateState(WAITING)
        if op.status == OperationStatus.SUCCEEDED.value:
            return UpdateState(FAILED, CAME_BACK)
        if op.status == OperationStatus.CANCELLED.value:
            reason = "cancelled"
        else:
            reason = op.failure_reason if op.failure_reason in REASONS else OTHER
        after = {IMAGE: IMAGE_RETRY_AFTER}.get(reason, RETRY_AFTER if reason in PASSING else None)
        ended = op.finished_at or op.created_at
        return UpdateState(FAILED, reason, ended + after if after else None)

    # --- start ------------------------------------------------------------------------------

    async def _start(
        self, db: AsyncSession, node: Node, requested_by: str, now: datetime
    ) -> Operation:
        """Creates the operation; the caller commits, then calls :meth:`kick_child`."""
        return await self.create_child(
            db,
            type_=TYPE_AGENT_UPDATE,
            node_id=node.id,
            stack_id=None,
            restore_id=None,
            parent_id=None,
            requested_by=requested_by,
            params={
                "image": await settings_store.get(db, settings_store.AGENT_IMAGE),
                "version": self.version,
                "from_version": node.agent_version,
            },
            now=now,
        )

    async def request(self, db: AsyncSession, node: Node, user_id: UUID) -> Operation:
        """An administrator's "update now", also after a failure. The caller records the audit
        entry, commits and calls :meth:`kick_child`; it holds ``starting`` until the commit."""
        state = (await self.states(db, [node])).get(node.id)
        if state is None:
            raise StackError("the agent is up to date", code="agent_up_to_date")
        if state.state == BY_HAND:
            raise StackError("this agent can only be updated by hand", code="agent_outdated")
        if state.state == UPDATING or await self._open(db):
            raise StackError("an agent update is running", code="update_open")
        if self.ready_conn(node.id) is None:
            raise StackError("the node is not connected", code="node_not_connected")
        return await self._start(db, node, str(user_id), utcnow())

    async def _open(self, db: AsyncSession) -> bool:
        return (
            await db.scalar(
                select(Operation.id).where(self._scope(), Operation.status.not_in(FINAL)).limit(1)
            )
            is not None
        )

    async def _next(self, db: AsyncSession, now: datetime) -> Node | None:
        """The node to update now by itself, if any."""
        if (
            not await settings_store.get(db, settings_store.AGENT_AUTO_UPDATE)
            or self.runtime.keys is None
            or await self._open(db)
        ):
            return None
        nodes = await self._nodes(db)
        states = await self.states(db, nodes)
        if any(s.state == FAILED and s.reason in STOPPERS for s in states.values()):
            return None
        busy = set(
            await db.scalars(
                select(ResourceLock.resource_id).where(
                    ResourceLock.resource_type == LockResource.NODE.value
                )
            )
        )
        found = None
        for node in nodes:
            s = states.get(node.id)
            if s is None or node.id in busy or self.ready_conn(node.id) is None:
                continue
            if s.state == WAITING or (s.retry_at is not None and s.retry_at <= now):
                found = node
                break
        if found is None or await self.runtime.recovery_hold.held(db):
            return None
        maintained = await db.scalar(
            select(MaintenancePass.id).where(MaintenancePass.state.in_(OPEN_PASS)).limit(1)
        )
        return found if maintained is None else None

    async def _nodes(self, db: AsyncSession) -> list[Node]:
        return list(
            await db.scalars(
                select(Node)
                .where(Node.deleted_at.is_(None), Node.status == NodeStatus.ACTIVE.value)
                .order_by(Node.name, Node.id)
            )
        )

    # --- sweep ------------------------------------------------------------------------------

    async def sweep(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        async with read_session(self.runtime.session_factory) as db:
            running = await self._open(db)
        if running:
            await self.sweep_children(now)
            await self._give_up_lost(now)
        await self._alerts()
        await self._start_automatic(now)
        if self._last_purge is None or now - self._last_purge >= timedelta(days=1):
            self._last_purge = now
            await self.purge(now)

    async def _start_automatic(self, now: datetime) -> None:
        async with read_session(self.runtime.session_factory) as db:
            if await self._next(db, now) is None:
                return
        if await self.runtime.rounds_gate.busy():  # a round never waits for an update
            return
        async with self.starting, self.runtime.session_factory() as db:
            node = await self._next(db, now)
            if node is None:
                return
            op = await self._start(db, node, audit.SYSTEM, now)
            op_id, name = op.id, node.name
            await db.commit()
        log.info("agent of node %s: update to %s", name, self.version)
        self.kick_child(op_id)

    async def _alerts(self) -> None:
        """One alert per node that needs someone: by hand, or after a failed update."""
        async with read_session(self.runtime.session_factory) as db:
            nodes = await self._nodes(db)
            states = await self.states(db, nodes)
            automatic = await settings_store.get(db, settings_store.AGENT_AUTO_UPDATE)
            open_ = set(
                await db.scalars(
                    select(Alert.node_id).where(
                        Alert.event == EventId.AGENT_OUTDATED.value,
                        Alert.status == AlertStatus.OPEN.value,
                    )
                )
            )
        wanted = {
            i
            for i, s in states.items()
            if s.state == BY_HAND
            or (s.state == FAILED and s.reason not in PASSING)
            or (s.state == WAITING and not automatic)
        }
        # While it is updating, an open alert waits for the outcome.
        current = {n.id for n in nodes if n.id not in states}
        todo = [n for n in nodes if n.id in wanted - open_ or n.id in current & open_]
        if not todo:
            return
        async with self.runtime.session_factory() as db:
            for n in todo:
                if n.id in wanted:
                    state = states[n.id]
                    reason = OFF if state.state == WAITING else state.reason or state.state
                    await alerts.agent_outdated(db, n, n.agent_version or "?", reason)
                else:
                    await alerts.agent_up_to_date(db, n.id)
            await db.commit()

    async def _give_up_lost(self, now: datetime) -> None:
        """An update whose outcome is lost ends and gives the node back."""
        async with self.runtime.session_factory() as db:
            for op in await db.scalars(
                select(Operation)
                .where(
                    self._scope(),
                    Operation.status == OperationStatus.UNKNOWN.value,
                    Operation.unknown_since <= now - LOST_AFTER,
                )
                .with_for_update()
            ):
                assert op.unknown_since is not None
                absent = (op.params or {}).get("journal_absent_at")
                if absent or op.unknown_since <= now - LOST_AT_LAST:
                    await self.finalize_child(db, op, OperationStatus.FAILED, LOST, now)
            await db.commit()

    async def purge(self, now: datetime) -> None:
        async with self.runtime.session_factory() as db:
            old = list(
                await db.scalars(
                    select(Operation.id).where(
                        self._scope(),
                        Operation.status.in_(FINAL),
                        Operation.finished_at < now - HISTORY,
                    )
                )
            )
            if not old:
                return
            await db.execute(delete(OperationLog).where(OperationLog.operation_id.in_(old)))
            await db.execute(delete(OperationStep).where(OperationStep.operation_id.in_(old)))
            await db.execute(delete(Operation).where(Operation.id.in_(old)))
            await db.commit()
