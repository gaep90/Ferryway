"""Run engine of the backup rounds (stage 8 design, "Run engine").

A run groups the stacks of its round by node into lanes. Lanes work in parallel, at most
``max_parallel_nodes`` of one run at a time; inside a lane the stacks go one after the other in
round order, each as a stage 6 backup operation: the next one is handed over only when the
previous one is final or ``unknown`` (owner decision of 9 Dec: one backup at a time on a node;
the stage 6 node lock is the second layer).

Everything is driven from the database by :meth:`RunEngine.advance`, called by the scheduler
tick under the service lock, so a restart loses nothing but the in-memory wake-ups. A hand-over
is three short transactions (checks and ``handing_over``; ``BackupService.request`` with its
own session; the operation id): a crash in between leaves an item the adoption lookup resolves,
never an operation without an owner, and no write transaction is open while stage 6 works.

:func:`dispatch_allowed` is the stage 6 re-check right before a round's operation is sent
(specification, "consegna delle operazioni").
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.backup import model as bm
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Node,
    NodeStatus,
    Operation,
    OperationStatus,
    Stack,
    StackStatus,
)
from ferryway_central.db.models_operations import BackupCopy, CopyKind
from ferryway_central.db.models_schedules import (
    ItemState,
    LaneState,
    RunStatus,
    RunTrigger,
    Schedule,
    ScheduleItem,
    ScheduleRun,
    ScheduleRunItem,
    ScheduleRunLane,
    ScheduleScope,
)
from ferryway_central.schedule import model as sm

if TYPE_CHECKING:
    from ferryway_central.backup.service import BackupService
    from ferryway_central.schedule.service import ScheduleService

log = logging.getLogger(__name__)

FINAL_ITEM = frozenset(
    {
        ItemState.SUCCEEDED.value,
        ItemState.FAILED.value,
        ItemState.SKIPPED.value,
        ItemState.CANCELLED.value,
    }
)
LANE_FREE = FINAL_ITEM | {ItemState.UNKNOWN.value}
"""Item states after which the lane hands over its next item (Resolved 9). A lane left with
only such items keeps its slot while an ``unknown`` node may still work (Resolved 38)."""
FOLLOWED = (
    ItemState.HANDING_OVER.value,
    ItemState.QUEUED.value,
    ItemState.RUNNING.value,
    ItemState.UNKNOWN.value,
)
_OP_FINAL = {
    OperationStatus.SUCCEEDED.value: ItemState.SUCCEEDED,
    OperationStatus.FAILED.value: ItemState.FAILED,
    OperationStatus.CANCELLED.value: ItemState.CANCELLED,
    OperationStatus.SKIPPED.value: ItemState.SKIPPED,
}
_MAX_STEPS = 2000
"""Hand-overs per run per tick at most (a round has at most 500 stacks)."""


class NodeState:
    REACHABLE = "reachable"
    WAITING = "waiting"
    UNREACHABLE = "unreachable"
    REVOKED = "revoked"


@dataclass
class _Ctx:
    """Rows of one run loaded in a transaction."""

    run: ScheduleRun
    schedule: Schedule | None


async def _owner(db: AsyncSession, op: Operation) -> ScheduleRunItem | None:
    """The run item that owns ``op``: by operation id, through the stage 6 retry chain, or the
    item of that round and stack being handed over (the operation is created before the item
    stores its id, and stage 6 may already be dispatching it)."""
    item = await db.scalar(select(ScheduleRunItem).where(ScheduleRunItem.operation_id == op.id))
    if item is not None:
        return item
    previous = op.retry_of
    for _ in range(4):
        if previous is None:
            break
        item = await db.scalar(
            select(ScheduleRunItem).where(
                or_(
                    ScheduleRunItem.operation_id == previous,
                    ScheduleRunItem.first_operation_id == previous,
                )
            )
        )
        if item is not None:
            return item
        previous = await db.scalar(select(Operation.retry_of).where(Operation.id == previous))
    if op.stack_id is None or op.schedule_id is None:
        return None
    item = await db.scalar(
        select(ScheduleRunItem)
        .join(ScheduleRun, ScheduleRun.id == ScheduleRunItem.run_id)
        .where(
            ScheduleRun.schedule_id == op.schedule_id,
            ScheduleRunItem.stack_id == op.stack_id,
            ScheduleRunItem.state == ItemState.HANDING_OVER.value,
            ScheduleRunItem.operation_id.is_(None),
        )
        .order_by(ScheduleRunItem.handed_over_at.desc())
        .limit(1)
    )
    return item


async def _in_round(db: AsyncSession, schedule_id: UUID, stack_id: UUID | None) -> bool:
    if stack_id is None:
        return False
    found = await db.scalar(
        select(ScheduleItem.id).where(
            ScheduleItem.schedule_id == schedule_id, ScheduleItem.stack_id == stack_id
        )
    )
    return found is not None


async def inactive_reason(
    db: AsyncSession, run: ScheduleRun, schedule: Schedule | None, stack_id: UUID | None
) -> str | None:
    """Why a round's operation may no longer go out, or None when it may (Resolved 15)."""
    if run.cancel_requested_at is not None:
        return sm.CANCELLED
    if run.interrupted_at is not None:
        return sm.CENTRAL_RESTARTED
    if run.status != RunStatus.RUNNING.value:
        return sm.ROUND_INACTIVE
    if schedule is None or schedule.deleted_at is not None:
        return sm.SCHEDULE_DELETED
    if run.trigger_kind == RunTrigger.SCHEDULED.value and not schedule.enabled:
        return sm.SCHEDULE_DISABLED
    if not await _in_round(db, schedule.id, stack_id):
        return sm.REMOVED_FROM_SCHEDULE
    return None


async def dispatch_allowed(db: AsyncSession, op: Operation) -> bool:
    """Stage 6 ``_round_active``: True for a manual backup (no round) and for a round's
    operation whose run is running, not cancelled nor interrupted, whose round still exists
    (and is enabled, for a scheduled run) and still holds the stack. An operation with a
    round and no owning run item is refused."""
    if op.schedule_id is None:
        return True
    item = await _owner(db, op)
    if item is None:
        return False
    run = await db.get(ScheduleRun, item.run_id)
    if run is None:
        return False
    schedule = await db.get(Schedule, run.schedule_id)
    return await inactive_reason(db, run, schedule, item.stack_id) is None


def _seconds(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, round((end - start).total_seconds()))


class RunEngine:
    def __init__(self, service: "ScheduleService") -> None:
        self.service = service
        self.runtime = service.runtime
        self._request_errors: set[UUID] = set()
        """Items left ``handing_over`` because ``request`` raised an unexpected error: the
        operation may exist (a lost answer). When the adoption finds none, the item ends
        ``skipped`` ``request_failed`` instead of being handed over again (no endless retry).
        In memory only: after a restart :meth:`interrupt` decides."""

    @property
    def backups(self) -> "BackupService":
        backups = self.runtime.backups
        if backups is None:
            raise RuntimeError("the backup service is not running")
        return backups

    # --- nodes ------------------------------------------------------------------------------

    def node_state(self, node: Node | None, now: datetime) -> str:
        """Stage 3 reachability, with the reconnect allowance of the design: no open channel but
        a frame less than 90 s ago (or the central started less than 90 s ago) waits."""
        if node is None or node.deleted_at is not None or node.status != NodeStatus.ACTIVE.value:
            return NodeState.REVOKED
        hub = self.runtime.channels
        if hub.reachable(node.id, now):
            return NodeState.REACHABLE
        conn = hub.get(node.id)
        last = conn.last_frame_at if conn is not None else node.last_seen_at
        horizon = self.service.started_at
        if last is not None and last > horizon:
            horizon = last
        if now < horizon + sm.RECONNECT_WINDOW:
            return NodeState.WAITING
        return NodeState.UNREACHABLE

    # --- item outcomes ----------------------------------------------------------------------

    async def _final(
        self,
        db: AsyncSession,
        item: ScheduleRunItem,
        state: ItemState,
        reason: str | None,
        now: datetime,
        *,
        node_name: str | None = None,
    ) -> None:
        """Give ``item`` a final state; a skip with an alerted reason raises ``backup_failed``
        (``skipped_<code>``) through the hooks."""
        item.state = state.value
        item.reason = reason
        item.finished_at = item.finished_at or now
        item.unknown_since = None
        if state == ItemState.SKIPPED and reason in sm.ALERTED_SKIPS and item.stack_id:
            stack = await db.get(Stack, item.stack_id)
            if stack is not None:
                if node_name is None:
                    node = await db.get(Node, stack.node_id)
                    node_name = node.name if node else None
                await self.runtime.schedule_alerts.backup_skipped(
                    db, stack, node_name, f"skipped_{reason}"
                )

    async def _mirror(
        self,
        db: AsyncSession,
        ctx: _Ctx,
        item: ScheduleRunItem,
        op: Operation | None,
        now: datetime,
        *,
        late: bool = False,
        depth: int = 0,
    ) -> None:
        """Copy the state of the item's operation (design, "Following the operation")."""
        if op is None:
            await self._final(db, item, ItemState.FAILED, sm.OPERATION_MISSING, now)
            item.late = late
            return
        status = op.status
        if status == OperationStatus.PENDING.value:
            item.state = ItemState.QUEUED.value
            item.unknown_since = None
            return
        if status in (OperationStatus.SENT.value, OperationStatus.RUNNING.value):
            item.state = ItemState.RUNNING.value
            item.started_at = item.started_at or op.sent_at or now
            item.unknown_since = None
            return
        if status == OperationStatus.UNKNOWN.value:
            item.state = ItemState.UNKNOWN.value
            item.unknown_since = item.unknown_since or op.unknown_since or now
            return
        if status == OperationStatus.FAILED.value and op.failure_reason == "preflight_locked":
            retry = await db.scalar(
                select(Operation)
                .where(Operation.retry_of == op.id)
                .order_by(Operation.created_at)
                .limit(1)
            )
            if retry is not None and depth < 2:
                item.first_operation_id = item.first_operation_id or op.id
                item.operation_id = retry.id
                await self._mirror(db, ctx, item, retry, now, late=late, depth=depth + 1)
                return
            if retry is None and now - (op.finished_at or now) < sm.RETRY_FOLLOW:
                item.state = ItemState.RUNNING.value  # waits for the stage 6 retry
                return
        state = _OP_FINAL.get(status)
        if state is None:  # pragma: no cover - every stored state is handled above
            return
        reason = None if state == ItemState.SUCCEEDED else op.failure_reason
        if state == ItemState.SKIPPED and reason == sm.ROUND_INACTIVE and not late:
            reason = await inactive_reason(db, ctx.run, ctx.schedule, item.stack_id) or reason
        item.started_at = item.started_at or op.sent_at
        item.duration_s = _seconds(op.sent_at, op.finished_at)
        copy = await db.scalar(select(BackupCopy).where(BackupCopy.operation_id == op.id))
        if copy is not None:
            item.complete = copy.complete
            if copy.downtime_ms is not None:
                item.downtime_s = round(copy.downtime_ms / 1000)
        await self._final(db, item, state, reason, op.finished_at or now)
        item.late = late

    # --- start ------------------------------------------------------------------------------

    async def _start(self, db: AsyncSession, run: ScheduleRun, now: datetime) -> None:
        """Snapshot the round's stacks into lanes and items; check every lane's node."""
        entries = list(
            await db.execute(
                select(ScheduleItem, Stack)
                .join(Stack, Stack.id == ScheduleItem.stack_id)
                .where(ScheduleItem.schedule_id == run.schedule_id)
                .order_by(ScheduleItem.position)
            )
        )
        lanes: dict[UUID, ScheduleRunLane] = {}
        for _, stack in entries:
            if stack.deleted_at is None and stack.node_id not in lanes:
                node = await db.get(Node, stack.node_id)
                lanes[stack.node_id] = ScheduleRunLane(
                    run_id=run.id,
                    node_id=stack.node_id,
                    node_name=node.name if node else "",
                    position=len(lanes),
                    state=LaneState.WAITING.value,
                )
        db.add_all(lanes.values())
        await db.flush()  # no ORM relationship orders the inserts: lanes before items
        lane_items: dict[UUID, list[ScheduleRunItem]] = {lane.id: [] for lane in lanes.values()}
        for position, (_, stack) in enumerate(entries):
            lane = None if stack.deleted_at is not None else lanes[stack.node_id]
            item = ScheduleRunItem(
                run_id=run.id,
                lane_id=lane.id if lane else None,
                position=position,
                stack_id=stack.id,
                stack_name=stack.name,
                state=(ItemState.PENDING if lane else ItemState.SKIPPED).value,
                reason=None if lane else sm.STACK_DELETED,
                finished_at=None if lane else now,
                late=False,
            )
            db.add(item)
            if lane is not None:
                lane_items[lane.id].append(item)
        await db.flush()
        run.started_at = now
        if run.interrupted_at is None:
            for lane in lanes.values():
                await self._check_lane_at_start(db, lane, lane_items[lane.id], now)
        await audit.record(
            db,
            action="schedule_run.start",
            actor=audit.SYSTEM,
            target=f"schedule:{run.schedule_id}",
            detail={"run": str(run.id), "trigger": run.trigger_kind, "stacks": len(entries)},
            at=now,
        )

    async def _check_lane_at_start(
        self,
        db: AsyncSession,
        lane: ScheduleRunLane,
        items: Sequence[ScheduleRunItem],
        now: datetime,
    ) -> None:
        node = await db.get(Node, lane.node_id)
        state = self.node_state(node, now)
        if state == NodeState.REACHABLE:
            await self.runtime.schedule_alerts.node_back_for_rounds(db, lane.node_id)
        elif state in (NodeState.UNREACHABLE, NodeState.REVOKED):
            await self._skip_lane(db, lane, items, node, state, now)

    async def _skip_lane(
        self,
        db: AsyncSession,
        lane: ScheduleRunLane,
        items: Sequence[ScheduleRunItem],
        node: Node | None,
        state: str,
        now: datetime,
    ) -> None:
        """The pending items of the lane are skipped: its node is unreachable or revoked."""
        reason = sm.NODE_REVOKED if state == NodeState.REVOKED else sm.NODE_UNREACHABLE
        skipped = [i for i in items if i.state == ItemState.PENDING.value]
        for item in skipped:
            await self._final(db, item, ItemState.SKIPPED, reason, now, node_name=lane.node_name)
        handed = any(i.state != ItemState.SKIPPED.value for i in items)
        lane.state = (LaneState.DONE if handed else LaneState.SKIPPED).value
        lane.finished_at = now
        if reason == sm.NODE_UNREACHABLE and skipped and node is not None:
            await self.runtime.schedule_alerts.stacks_skipped_node_unreachable(
                db, node, [i.stack_name for i in skipped]
            )

    # --- advance ----------------------------------------------------------------------------

    async def advance_all(self, now: datetime) -> None:
        async with read_session(self.runtime.session_factory) as db:
            run_ids = list(
                await db.scalars(
                    select(ScheduleRun.id)
                    .where(ScheduleRun.status == RunStatus.RUNNING.value)
                    .order_by(ScheduleRun.created_at, ScheduleRun.id)
                )
            )
        for run_id in run_ids:
            try:
                await self.advance(run_id, now)
            except Exception:
                log.exception("round run %s could not advance", run_id)
                try:
                    await self.service.finisher.give_up(run_id, now)
                except Exception:
                    log.exception("round run %s could not be closed", run_id)
        await self.follow_late(now)

    async def advance(self, run_id: UUID, now: datetime) -> None:
        """One step of a running run: start it, follow its operations, hand over the next
        stacks, close it when every stack has an outcome."""
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is None or run.status != RunStatus.RUNNING.value:
                return
            if run.started_at is None:
                await self._start(db, run, now)
            await self._sync(db, run, now)
            await db.commit()
        blocked: set[UUID] = set()
        for _ in range(_MAX_STEPS):
            item_id = await self._next(run_id, now, blocked)
            if item_id is None:
                break
            await self._hand_over(item_id, now, blocked)
        await self.service.finisher.maybe_close(run_id, now)

    async def _sync(self, db: AsyncSession, run: ScheduleRun, now: datetime) -> None:
        schedule = await db.get(Schedule, run.schedule_id)
        ctx = _Ctx(run, schedule)
        items = list(
            await db.scalars(
                select(ScheduleRunItem).where(
                    ScheduleRunItem.run_id == run.id, ScheduleRunItem.state.in_(FOLLOWED)
                )
            )
        )
        for item in items:
            if item.state == ItemState.HANDING_OVER.value and item.operation_id is None:
                await self._resolve_handing_over(db, run, item, now)
                continue
            if item.operation_id is None:
                await self._final(db, item, ItemState.FAILED, sm.OPERATION_MISSING, now)
                continue
            op = await db.get(Operation, item.operation_id, populate_existing=True)
            await self._mirror(db, ctx, item, op, now)

    async def adopt(
        self, db: AsyncSession, run: ScheduleRun, item: ScheduleRunItem
    ) -> Operation | None:
        """The operation created for a hand-over whose answer was lost: a backup of that stack
        with the round's id, created at or after the hand-over."""
        if item.stack_id is None or item.handed_over_at is None:
            return None
        claimed = select(ScheduleRunItem.operation_id).where(
            ScheduleRunItem.operation_id.is_not(None)
        )
        op: Operation | None = await db.scalar(
            select(Operation)
            .where(
                Operation.type == bm.TYPE_BACKUP,
                Operation.stack_id == item.stack_id,
                Operation.schedule_id == run.schedule_id,
                Operation.created_at >= item.handed_over_at,
                Operation.retry_of.is_(None),
                Operation.id.not_in(claimed),
            )
            .order_by(Operation.created_at)
            .limit(1)
        )
        return op

    async def _resolve_handing_over(
        self, db: AsyncSession, run: ScheduleRun, item: ScheduleRunItem, now: datetime
    ) -> None:
        if item.handed_over_at is not None and now - item.handed_over_at < sm.HANDOVER_STALE:
            return
        op = await self.adopt(db, run, item)
        failed = item.id in self._request_errors
        self._request_errors.discard(item.id)
        if op is not None:
            item.operation_id = op.id
            item.state = ItemState.QUEUED.value
        elif failed:
            await self._final(db, item, ItemState.SKIPPED, sm.REQUEST_FAILED, now)
        else:
            item.state = ItemState.PENDING.value
            item.handed_over_at = None

    async def _next(self, run_id: UUID, now: datetime, blocked: set[UUID]) -> UUID | None:
        """Lane bookkeeping in one transaction; returns the next item to hand over."""
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            if run is None or run.status != RunStatus.RUNNING.value or run.started_at is None:
                return None
            lanes = list(
                await db.scalars(
                    select(ScheduleRunLane)
                    .where(ScheduleRunLane.run_id == run_id)
                    .order_by(ScheduleRunLane.position)
                )
            )
            items = list(
                await db.scalars(
                    select(ScheduleRunItem)
                    .where(ScheduleRunItem.run_id == run_id)
                    .order_by(ScheduleRunItem.position)
                )
            )
            by_lane: dict[UUID, list[ScheduleRunItem]] = {lane.id: [] for lane in lanes}
            for item in items:
                if item.lane_id is not None:
                    by_lane[item.lane_id].append(item)
            stop = None
            if run.cancel_requested_at is not None:
                stop = (ItemState.CANCELLED, sm.CANCELLED)
            elif run.interrupted_at is not None:
                stop = (ItemState.SKIPPED, sm.CENTRAL_RESTARTED)
            if stop is not None:
                for item in items:
                    if item.state == ItemState.PENDING.value:
                        await self._final(db, item, stop[0], stop[1], now)
            for lane in lanes:
                rest = [i for i in by_lane[lane.id] if i.state not in LANE_FREE]
                if lane.state in (LaneState.ACTIVE.value, LaneState.WAITING.value) and not rest:
                    if lane.state == LaneState.ACTIVE.value and await self._may_still_work(
                        db, lane, by_lane[lane.id], now
                    ):
                        continue
                    lane.state = LaneState.DONE.value
                    lane.finished_at = now
            active = [lane for lane in lanes if lane.state == LaneState.ACTIVE.value]
            for lane in lanes:
                if lane.state != LaneState.WAITING.value or lane.id in blocked:
                    continue
                # A run created before the cap may hold a larger value.
                if len(active) >= min(run.max_parallel_nodes, sm.PARALLEL_NODES_CAP):
                    break
                node = await db.get(Node, lane.node_id)
                state = self.node_state(node, now)
                if state == NodeState.REACHABLE:
                    lane.state = LaneState.ACTIVE.value
                    lane.started_at = now
                    active.append(lane)
                elif state != NodeState.WAITING:
                    await self._skip_lane(db, lane, by_lane[lane.id], node, state, now)
            chosen: UUID | None = None
            for lane in active:
                if lane.id in blocked:
                    continue
                current = next((i for i in by_lane[lane.id] if i.state not in LANE_FREE), None)
                if current is not None and current.state == ItemState.PENDING.value:
                    chosen = current.id
                    break
            await db.commit()
            return chosen

    async def _may_still_work(
        self,
        db: AsyncSession,
        lane: ScheduleRunLane,
        items: Sequence[ScheduleRunItem],
        now: datetime,
    ) -> bool:
        """An active lane whose last items are ``unknown`` keeps its slot while its node is
        reachable or reconnecting (the node may still be copying; its ``Resync`` tells soon),
        at most for the 60-minute bound of Resolved 9: the cap of nodes working together
        (owner decision of 10 Dec) counts it. A node unreachable past the reconnect allowance
        gives the slot up."""
        unknown = [
            i
            for i in items
            if i.state == ItemState.UNKNOWN.value
            and now - (i.unknown_since or now) < sm.UNKNOWN_CLOSE_AFTER
        ]
        if not unknown:
            return False
        node = await db.get(Node, lane.node_id)
        return self.node_state(node, now) in (NodeState.REACHABLE, NodeState.WAITING)

    async def _handover_check(
        self,
        db: AsyncSession,
        run: ScheduleRun,
        schedule: Schedule | None,
        lane: ScheduleRunLane,
        item: ScheduleRunItem,
        now: datetime,
    ) -> tuple[ItemState, str] | str | None:
        """The checks of the design's hand-over table, in order. Returns None (send), a node
        state for the whole lane (:class:`NodeState`), or the item's outcome."""
        if run.cancel_requested_at is not None:
            return ItemState.CANCELLED, sm.CANCELLED
        if run.interrupted_at is not None:
            return ItemState.SKIPPED, sm.CENTRAL_RESTARTED
        if schedule is None or schedule.deleted_at is not None:
            return ItemState.SKIPPED, sm.SCHEDULE_DELETED
        if run.trigger_kind == RunTrigger.SCHEDULED.value and not schedule.enabled:
            return ItemState.SKIPPED, sm.SCHEDULE_DISABLED
        if not await _in_round(db, schedule.id, item.stack_id):
            return ItemState.SKIPPED, sm.REMOVED_FROM_SCHEDULE
        stack = await db.get(Stack, item.stack_id) if item.stack_id else None
        if stack is None or stack.deleted_at is not None:
            return ItemState.SKIPPED, sm.STACK_DELETED
        if stack.status != StackStatus.PRESENT.value:
            return ItemState.SKIPPED, sm.STACK_MISSING
        if stack.node_id != lane.node_id:
            return ItemState.SKIPPED, sm.STACK_MOVED
        node = await db.get(Node, lane.node_id)
        state = self.node_state(node, now)
        if state != NodeState.REACHABLE:
            return state
        open_ops = list(
            await db.scalars(
                select(Operation.type).where(
                    Operation.stack_id == stack.id,
                    Operation.type.in_((sm.RESTORE_TYPE, *sm.LONG_STACK_TYPES)),
                    Operation.status.in_(bm.ACTIVE),
                )
            )
        )
        if sm.RESTORE_TYPE in open_ops:
            return ItemState.SKIPPED, sm.RESTORE_IN_PROGRESS
        if open_ops:
            return ItemState.SKIPPED, sm.STACK_BUSY
        return None

    async def _hand_over(self, item_id: UUID, now: datetime, blocked: set[UUID]) -> None:
        # 1. checks, then handing_over
        async with self.runtime.session_factory() as db:
            item = await db.get(ScheduleRunItem, item_id)
            if item is None or item.state != ItemState.PENDING.value or item.lane_id is None:
                return
            run = await db.get(ScheduleRun, item.run_id)
            lane = await db.get(ScheduleRunLane, item.lane_id)
            assert run is not None and lane is not None
            schedule = await db.get(Schedule, run.schedule_id)
            outcome = await self._handover_check(db, run, schedule, lane, item, now)
            if outcome == NodeState.WAITING:
                blocked.add(lane.id)
                return
            if isinstance(outcome, str):
                rest = list(
                    await db.scalars(
                        select(ScheduleRunItem)
                        .where(ScheduleRunItem.lane_id == lane.id)
                        .order_by(ScheduleRunItem.position)
                    )
                )
                node = await db.get(Node, lane.node_id)
                await self._skip_lane(db, lane, rest, node, outcome, now)
                await db.commit()
                return
            if outcome is not None:
                await self._final(db, item, outcome[0], outcome[1], now, node_name=lane.node_name)
                await db.commit()
                return
            item.state = ItemState.HANDING_OVER.value
            item.handed_over_at = now
            stack_id = item.stack_id
            assert stack_id is not None
            requested_by = run.requested_by
            kind = CopyKind.SCHEDULED if run.trigger_kind == "scheduled" else CopyKind.MANUAL
            schedule_id = run.schedule_id
            scope = await db.get(ScheduleScope, schedule_id)
            destination_id = scope.destination_id if scope else None
            wait = await self.service.queue_wait(db)
            await db.commit()
        # 2. the stage 6 request (its own session and commit)
        op_id: UUID | None = None
        refusal: str | None = None
        lost = False
        from ferryway_central.backup.service import BackupRefusedError

        try:
            op_id, _ = await self.backups.request(
                stack_id,
                requested_by,
                kind=kind,
                schedule_id=schedule_id,
                queue_deadline=wait,
                destination_id=destination_id,
            )
        except BackupRefusedError as err:
            refusal = sm.REFUSAL_REASONS.get(err.code, sm.REQUEST_FAILED)
        except Exception:
            # The operation may have been committed before the error (a lost answer): the item
            # stays handing_over and the adoption lookup decides after HANDOVER_STALE.
            log.exception("the backup of a round's stack could not be requested")
            lost = True
        # 3. the operation id, or the refusal
        async with self.runtime.session_factory() as db:
            item = await db.get(ScheduleRunItem, item_id)
            if item is None or item.state != ItemState.HANDING_OVER.value:
                await db.commit()
                return
            if lost:
                self._request_errors.add(item.id)
            elif op_id is not None:
                item.operation_id = op_id
                item.state = ItemState.QUEUED.value
            else:
                await self._final(db, item, ItemState.SKIPPED, refusal, now)
            await db.commit()

    async def follow_late(self, now: datetime) -> None:
        """Results that arrive after their run closed update the item (``late``); the run's
        status, summary and ping are not sent again."""
        late = (
            select(ScheduleRunItem, ScheduleRun)
            .join(ScheduleRun, ScheduleRun.id == ScheduleRunItem.run_id)
            .where(
                ScheduleRun.status != RunStatus.RUNNING.value,
                ScheduleRunItem.state.in_(FOLLOWED),
                ScheduleRunItem.operation_id.is_not(None),
            )
        )
        # Read first: an idle tick never takes SQLite's write lock.
        async with read_session(self.runtime.session_factory) as db:
            if (await db.execute(late.limit(1))).first() is None:
                return
        async with self.runtime.session_factory() as db:
            rows = list(await db.execute(late))
            for item, run in rows:
                op = await db.get(Operation, item.operation_id, populate_existing=True)
                await self._mirror(db, _Ctx(run, None), item, op, now, late=True)
                if item.state not in FINAL_ITEM:
                    item.late = False
            await db.commit()

    # --- cancel and restart -----------------------------------------------------------------

    async def cancel(self, run_id: UUID, now: datetime) -> list[UUID]:
        """Mark the run cancelled; pending items are cancelled now. Returns the operations
        still queued, which the caller cancels through stage 6."""
        async with self.runtime.session_factory() as db:
            run = await db.get(ScheduleRun, run_id)
            assert run is not None
            run.cancel_requested_at = run.cancel_requested_at or now
            queued: list[UUID] = []
            for item in await db.scalars(
                select(ScheduleRunItem).where(ScheduleRunItem.run_id == run_id)
            ):
                if item.state == ItemState.PENDING.value:
                    await self._final(db, item, ItemState.CANCELLED, sm.CANCELLED, now)
                elif item.state not in FINAL_ITEM and item.operation_id is not None:
                    status = await db.scalar(
                        select(Operation.status).where(Operation.id == item.operation_id)
                    )
                    if status == OperationStatus.PENDING.value:  # sent or running: untouched
                        queued.append(item.operation_id)
            await db.commit()
        return queued

    async def interrupt(
        self, now: datetime, keep: frozenset[UUID] = frozenset()
    ) -> list[tuple[UUID, UUID]]:
        """Startup (Resolved 4): runs still ``running`` are interrupted, except ``keep`` (runs
        this process created before its startup ran: "run now" right after the setup).
        Pending items are skipped; items being handed over are adopted or skipped. Returns
        (item id, operation id) of the items whose operation may still wait in the stage 6
        queue."""
        waiting: list[tuple[UUID, UUID]] = []
        async with self.runtime.session_factory() as db:
            runs = [
                run
                for run in await db.scalars(
                    select(ScheduleRun).where(ScheduleRun.status == RunStatus.RUNNING.value)
                )
                if run.id not in keep
            ]
            for run in runs:
                run.interrupted_at = run.interrupted_at or now
                items = list(
                    await db.scalars(
                        select(ScheduleRunItem).where(
                            ScheduleRunItem.run_id == run.id,
                            ScheduleRunItem.state.in_(
                                (
                                    ItemState.PENDING.value,
                                    ItemState.HANDING_OVER.value,
                                    ItemState.QUEUED.value,
                                )
                            ),
                        )
                    )
                )
                for item in items:
                    if item.state == ItemState.HANDING_OVER.value and item.operation_id is None:
                        op = await self.adopt(db, run, item)
                        if op is not None:
                            item.operation_id = op.id
                            item.state = ItemState.QUEUED.value
                    if item.operation_id is not None:
                        status = await db.scalar(
                            select(Operation.status).where(Operation.id == item.operation_id)
                        )
                        if status == OperationStatus.PENDING.value:
                            waiting.append((item.id, item.operation_id))
                    else:
                        await self._final(db, item, ItemState.SKIPPED, sm.CENTRAL_RESTARTED, now)
            if runs:
                log.warning(
                    "%d round run(s) were in progress when the central stopped: the stacks not "
                    "yet started are skipped",
                    len(runs),
                )
            await db.commit()
        return waiting

    async def restarted(self, item_id: UUID, now: datetime) -> None:
        """The queued operation of an interrupted run was cancelled through stage 6."""
        async with self.runtime.session_factory() as db:
            item = await db.get(ScheduleRunItem, item_id)
            if item is not None and item.state not in FINAL_ITEM:
                op = await db.get(Operation, item.operation_id) if item.operation_id else None
                if op is None or op.status == OperationStatus.CANCELLED.value:
                    await self._final(db, item, ItemState.SKIPPED, sm.CENTRAL_RESTARTED, now)
            await db.commit()
