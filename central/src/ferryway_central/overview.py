"""The Overview page (stage 12 design, "API", ``GET /overview``; specification, "Interfaccia
web", page "Panoramica"): outcome of the last round, stacks without a recent copy, unreachable
nodes, space used per destination, open alerts and the stage 9 maintenance counts.

Every function takes ``now``; nothing here reads the clock.

"Recent copy" rule: a stack that belongs to an enabled round is listed when it has no complete
copy newer than its last planned run minus one hour. The last planned run is the newest run
time of any of its enabled rounds that is not before the round's ``active_since`` and is not
still running (a stack is judged against the previous run while its round runs). A stack that
was never backed up is always listed ("no copy yet"), also before its round's first run. A
stack in no enabled round is listed apart (``stacks_unscheduled``). Missing (stage 4) and
removed stacks are left out, as are stacks of removed nodes.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Node, NodeStatus, Stack, StackStatus
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy, CopyKind
from ferryway_central.db.models_schedules import (
    RunStatus,
    RunTrigger,
    Schedule,
    ScheduleItem,
    ScheduleRun,
)
from ferryway_central.db.types import UTCDateTime
from ferryway_central.maintenance.overview import overview_counts
from ferryway_central.notify.events import Severity
from ferryway_central.schedule.service import times_of
from ferryway_central.schedule.times import runs_between

RECENT_MARGIN = timedelta(hours=1)
"""A copy counts as recent when it is newer than the last planned run minus this margin."""
LOOKBACK = timedelta(days=8)
"""Rounds run at least once a week: the last planned run is within the last 8 days."""


class Hub(Protocol):
    """What the Overview needs from the channel registry."""

    def reachable(self, node_id: UUID, now: datetime | None = None) -> bool: ...

    def get(self, node_id: UUID) -> Any: ...


@dataclass(frozen=True, slots=True)
class StackCopyState:
    id: UUID
    name: str
    node_id: UUID
    node: str
    last_complete_copy_at: datetime | None
    scheduled: bool
    """The stack belongs to at least one enabled round."""
    last_planned_run_at: datetime | None
    """None for a stack in no enabled round, or in rounds that have not run yet."""

    @property
    def without_recent_copy(self) -> bool:
        """In an enabled round and no complete copy newer than the last planned run minus one
        hour; never backed up counts too."""
        if not self.scheduled:
            return False
        if self.last_complete_copy_at is None:
            return True
        if self.last_planned_run_at is None:
            return False
        return self.last_complete_copy_at <= self.last_planned_run_at - RECENT_MARGIN


def last_planned_run(schedule: Schedule, now: datetime, running: set[datetime]) -> datetime | None:
    """Newest planned run of ``schedule`` at or before ``now``, not before ``active_since`` and
    not in ``running`` (planned times of its scheduled runs still running). None when the round
    has no such run or its times are broken."""
    start = max(schedule.active_since - timedelta(microseconds=1), now - LOOKBACK)
    try:
        planned = runs_between(times_of(schedule), start, now)
    except ValueError:
        return None
    for at in reversed(planned):
        if at not in running:
            return at
    return None


async def _last_copies(db: AsyncSession) -> dict[UUID, datetime]:
    """Time of the newest complete, live copy of each stack (image copies left out)."""
    at = type_coerce(func.coalesce(BackupCopy.snapshot_time, BackupCopy.created_at), UTCDateTime)
    newest = type_coerce(func.max(at), UTCDateTime)
    rows = await db.execute(
        select(BackupCopy.stack_id, newest)
        .where(
            BackupCopy.complete.is_(True),
            BackupCopy.status.in_(LIVE_COPY_STATES),
            BackupCopy.kind != CopyKind.IMAGE.value,
        )
        .group_by(BackupCopy.stack_id)
    )
    return {stack_id: value for stack_id, value in rows if value is not None}


async def stack_copy_states(db: AsyncSession, now: datetime) -> list[StackCopyState]:
    """Every present stack with its newest complete copy and its last planned run."""
    stacks = list(
        await db.execute(
            select(Stack.id, Stack.name, Node.id, Node.name)
            .join(Node, Node.id == Stack.node_id)
            .where(
                Stack.deleted_at.is_(None),
                Stack.status == StackStatus.PRESENT.value,
                Node.deleted_at.is_(None),
            )
            .order_by(Node.name, Stack.name, Stack.id)
        )
    )
    rounds = {
        s.id: s
        for s in await db.scalars(
            select(Schedule).where(Schedule.enabled.is_(True), Schedule.deleted_at.is_(None))
        )
    }
    members: dict[UUID, list[UUID]] = defaultdict(list)
    if rounds:
        for schedule_id, stack_id in await db.execute(
            select(ScheduleItem.schedule_id, ScheduleItem.stack_id).where(
                ScheduleItem.schedule_id.in_(list(rounds))
            )
        ):
            members[stack_id].append(schedule_id)
    running: dict[UUID, set[datetime]] = defaultdict(set)
    for schedule_id, planned_at in await db.execute(
        select(ScheduleRun.schedule_id, ScheduleRun.planned_at).where(
            ScheduleRun.status == RunStatus.RUNNING.value,
            ScheduleRun.trigger_kind == RunTrigger.SCHEDULED.value,
        )
    ):
        running[schedule_id].add(planned_at)
    planned = {sid: last_planned_run(s, now, running.get(sid, set())) for sid, s in rounds.items()}
    copies = await _last_copies(db)
    out: list[StackCopyState] = []
    for stack_id, name, node_id, node_name in stacks:
        times = [t for t in (planned[sid] for sid in members.get(stack_id, [])) if t is not None]
        out.append(
            StackCopyState(
                id=stack_id,
                name=name,
                node_id=node_id,
                node=node_name,
                last_complete_copy_at=copies.get(stack_id),
                scheduled=stack_id in members,
                last_planned_run_at=max(times) if times else None,
            )
        )
    return out


async def last_round(db: AsyncSession) -> dict[str, Any] | None:
    """The newest run that is not running (a skipped run included), by end time: the latest
    outcome known. None before the first run."""
    ended = func.coalesce(ScheduleRun.finished_at, ScheduleRun.planned_at)
    row = (
        await db.execute(
            select(ScheduleRun, Schedule.name)
            .join(Schedule, Schedule.id == ScheduleRun.schedule_id)
            .where(ScheduleRun.status != RunStatus.RUNNING.value)
            .order_by(ended.desc(), ScheduleRun.created_at.desc(), ScheduleRun.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    run, name = row
    return {
        "id": run.id,
        "schedule_id": run.schedule_id,
        "name": name,
        "status": run.status,
        "reason": run.reason,
        "trigger": run.trigger_kind,
        "planned_at": run.planned_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "succeeded": run.count_succeeded,
        "failed": run.count_failed,
        "skipped": run.count_skipped,
        "cancelled": run.count_cancelled,
        "unknown": run.count_unknown,
    }


async def nodes_unreachable(
    db: AsyncSession, hub: Hub, now: datetime
) -> tuple[int, list[dict[str, Any]]]:
    """``(active nodes, unreachable ones)``. A node is unreachable when its channel is closed
    or silent (the Nodes page rule); ``since`` is the last time it was heard from (None: never
    connected). Revoked and removed nodes are left out."""
    nodes = list(
        await db.scalars(
            select(Node)
            .where(Node.deleted_at.is_(None), Node.status == NodeStatus.ACTIVE.value)
            .order_by(Node.name, Node.id)
        )
    )
    out = []
    for node in nodes:
        if hub.reachable(node.id, now):
            continue
        since = node.last_seen_at
        conn = hub.get(node.id)
        if conn is not None and (since is None or conn.last_frame_at > since):
            since = conn.last_frame_at
        out.append({"id": node.id, "name": node.name, "since": since})
    return len(nodes), out


async def destinations(db: AsyncSession) -> list[dict[str, Any]]:
    """Space per destination as stage 5 last measured it (None: not reported)."""
    rows = await db.scalars(select(Destination).order_by(Destination.name))
    return [
        {
            "id": d.id,
            "name": d.name,
            "kind": d.kind,
            "enabled": d.enabled,
            "status": d.status,
            "used_bytes": d.space_used,
            "free_bytes": d.space_free,
            "total_bytes": d.space_total,
            "space_at": d.space_at,
        }
        for d in rows
    ]


async def open_alerts(db: AsyncSession) -> dict[str, Any]:
    """Open alerts, in total and by severity (every severity present, zero included)."""
    by_severity = {sev.value: 0 for sev in Severity}
    for severity, count in await db.execute(
        select(Alert.severity, func.count())
        .where(Alert.status == AlertStatus.OPEN.value)
        .group_by(Alert.severity)
    ):
        by_severity[severity] = int(count)
    return {"open": sum(by_severity.values()), "open_by_severity": by_severity}


def _stack_out(s: StackCopyState) -> dict[str, Any]:
    return {
        "id": s.id,
        "name": s.name,
        "node_id": s.node_id,
        "node": s.node,
        "last_complete_copy_at": s.last_complete_copy_at,
        "last_planned_run_at": s.last_planned_run_at,
    }


async def overview(db: AsyncSession, hub: Hub, now: datetime) -> dict[str, Any]:
    """The ``GET /overview`` document."""
    stacks = await stack_copy_states(db, now)
    node_count, unreachable = await nodes_unreachable(db, hub, now)
    return {
        "generated_at": now,
        "last_round": await last_round(db),
        "stacks_total": len(stacks),
        "stacks_without_recent_copy": [_stack_out(s) for s in stacks if s.without_recent_copy],
        "stacks_unscheduled": [_stack_out(s) for s in stacks if not s.scheduled],
        "nodes_total": node_count,
        "nodes_unreachable": unreachable,
        "destinations": await destinations(db),
        "alerts": await open_alerts(db),
        "maintenance": await overview_counts(db, now),
    }
