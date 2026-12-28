"""The Overview page (stage 12 design, "API", ``GET /overview``; specification, "Interfaccia
web", page "Panoramica"): outcome of the last round, stacks without a recent copy, unreachable
nodes, space used per destination, open alerts and the stage 9 maintenance counts.

Every function takes ``now``; nothing here reads the clock.

"Recent copy" rule: a stack that belongs to an enabled round is listed when it has no complete
copy newer than its last planned run minus one hour. The last planned run is the newest run
time of any of its enabled rounds (:func:`last_planned_run`):

- a run time whose run is still running is passed over (the stack is judged against the
  previous run while its round runs), and so is a run time less than ``STALL`` old that has no
  run row yet (the scheduler creates it at its next tick);
- times from the round's ``active_since`` on count as they are. When there is none yet (the
  round was enabled or its timing changed and it has not run since), the stack is judged
  against the time before the newest one of its current times: a stale copy is still listed,
  and a round whose time just moved does not flag the copies of its last run.

A stack that was never backed up is always listed ("no copy yet"), also before its round's
first run. A stack in no enabled round is listed apart (``stacks_unscheduled``). Missing
(stage 4) and removed stacks are left out, as are stacks of removed nodes.

A copy's time is the node's snapshot time bounded by the central's clock, the stage 9
retention rule (:func:`ferryway_central.maintenance.plan.bounded_time`): outside its backup
operation's window it is the operation's start, and it is never later than the copy's arrival
at the central. A node whose clock is wrong can thus neither hide a stack nor flag one.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import case, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.backup.model import TYPE_BACKUP
from ferryway_central.db.models import (
    Component,
    ComponentKind,
    DefinitionSource,
    Node,
    NodeStatus,
    Operation,
    OperationStatus,
    Stack,
    StackKind,
    StackStatus,
)
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy, CopyKind
from ferryway_central.db.models_schedules import (
    ItemState,
    RunStatus,
    RunTrigger,
    Schedule,
    ScheduleItem,
    ScheduleRun,
    ScheduleRunItem,
)
from ferryway_central.maintenance.overview import overview_counts
from ferryway_central.maintenance.plan import OperationWindow, bounded_time
from ferryway_central.notify.events import Severity
from ferryway_central.schedule.model import STALL
from ferryway_central.schedule.service import next_run, times_of
from ferryway_central.schedule.times import runs_between
from ferryway_central.stacks.health import service_containers, stack_health

HISTORY = timedelta(days=28)
"""How far back the outcomes of each stack go: the longest calendar of the page."""
_ENDED_WITHOUT_OPERATION = (
    ItemState.SKIPPED.value,
    ItemState.CANCELLED.value,
    ItemState.FAILED.value,
)
RECENT_MARGIN = timedelta(hours=1)
"""A copy counts as recent when it is newer than the last planned run minus this margin."""
LOOKBACK = timedelta(days=15)
"""Rounds run at least once a week: the two newest planned runs are within the last 15 days."""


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
    """None for a stack in no enabled round, or in rounds with no planned run to judge by."""
    kind: str
    last_copy_bytes: int | None
    """Size of the newest complete copy; None without one, or when it was not reported."""
    next_run_at: datetime | None
    """The next run of any of its enabled rounds."""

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


def last_planned_run(
    schedule: Schedule, now: datetime, running: set[datetime], recorded: set[datetime]
) -> datetime | None:
    """The planned run of ``schedule`` its stacks are judged against (module docstring).
    ``running``: planned times of its scheduled runs still running; ``recorded``: planned
    times that have a scheduled run row, whatever its status. None when there is no such run
    or the round's times are broken."""
    try:
        planned = runs_between(times_of(schedule), now - LOOKBACK, now)
    except ValueError:
        return None
    judged = [at for at in planned if at not in running and (at in recorded or now - at >= STALL)]
    since = [at for at in judged if at >= schedule.active_since]
    if since:
        return since[-1]
    return judged[-2] if len(judged) >= 2 else None


def copy_time(
    stamp: datetime | None,
    arrived: datetime,
    retention_time: datetime | None,
    op: OperationWindow | None,
) -> datetime:
    """A copy's time on the central's clock (module docstring): its stored stage 9
    ``retention_time``, else the node's time bounded by the operation's window; never later
    than ``arrived``."""
    if retention_time is not None:
        at = retention_time
    else:
        at, _ = bounded_time(stamp or arrived, arrived, op)
    return min(at, arrived)


async def _last_copies(db: AsyncSession) -> dict[UUID, tuple[datetime, int | None]]:
    """Time and size of the newest complete, live copy of each stack (image copies left out), by
    :func:`copy_time`."""
    rows = await db.execute(
        select(
            BackupCopy.stack_id,
            BackupCopy.snapshot_time,
            BackupCopy.created_at,
            BackupCopy.retention_time,
            BackupCopy.size_bytes,
            Operation.id,
            Operation.created_at,
            Operation.sent_at,
            Operation.started_at,
            Operation.finished_at,
        )
        .outerjoin(Operation, Operation.id == BackupCopy.operation_id)
        .where(
            BackupCopy.complete.is_(True),
            BackupCopy.status.in_(LIVE_COPY_STATES),
            BackupCopy.kind != CopyKind.IMAGE.value,
            BackupCopy.hot.is_(False),
            BackupCopy.origin_copy_id.is_(None),  # its copy on a second destination
        )
    )
    out: dict[UUID, tuple[datetime, int | None]] = {}
    for stack_id, stamp, arrived, kept, size, op_id, created, sent, started, finished in rows:
        op = None if op_id is None else OperationWindow(created, sent, started, finished)
        at = copy_time(stamp, arrived, kept, op)
        if stack_id not in out or at > out[stack_id][0]:
            out[stack_id] = (at, size)
    return out


async def stack_copy_states(db: AsyncSession, now: datetime) -> list[StackCopyState]:
    """Every present stack with its newest complete copy and its last planned run."""
    stacks = list(
        await db.execute(
            select(
                Stack.id,
                Stack.name,
                # As the Stacks page labels it: a Compose project that Portainer deployed.
                case(
                    (
                        (Stack.kind == StackKind.COMPOSE.value)
                        & (
                            Stack.portainer_stack_id.is_not(None)
                            | (Stack.definition_source == DefinitionSource.PORTAINER.value)
                        ),
                        StackKind.PORTAINER.value,
                    ),
                    else_=Stack.kind,
                ),
                Node.id,
                Node.name,
            )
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
    recorded: dict[UUID, set[datetime]] = defaultdict(set)
    for schedule_id, planned_at, status in await db.execute(
        select(ScheduleRun.schedule_id, ScheduleRun.planned_at, ScheduleRun.status).where(
            ScheduleRun.trigger_kind == RunTrigger.SCHEDULED.value,
            ScheduleRun.planned_at > now - LOOKBACK,
        )
    ):
        recorded[schedule_id].add(planned_at)
        if status == RunStatus.RUNNING.value:
            running[schedule_id].add(planned_at)
    planned = {
        sid: last_planned_run(s, now, running.get(sid, set()), recorded.get(sid, set()))
        for sid, s in rounds.items()
    }
    upcoming = {sid: next_run(s, now) for sid, s in rounds.items()}
    copies = await _last_copies(db)
    out: list[StackCopyState] = []
    for stack_id, name, kind, node_id, node_name in stacks:
        ahead = [t for t in (upcoming[sid] for sid in members.get(stack_id, [])) if t is not None]
        copied_at, size = copies.get(stack_id, (None, None))
        times = [t for t in (planned[sid] for sid in members.get(stack_id, [])) if t is not None]
        out.append(
            StackCopyState(
                id=stack_id,
                name=name,
                node_id=node_id,
                node=node_name,
                last_complete_copy_at=copied_at,
                scheduled=stack_id in members,
                last_planned_run_at=max(times) if times else None,
                kind=kind,
                last_copy_bytes=size,
                next_run_at=min(ahead) if ahead else None,
            )
        )
    return out


async def stack_healths(db: AsyncSession) -> dict[UUID, str]:
    """Health of each stack with containers in its last inventory."""
    containers: dict[UUID, list[Component]] = defaultdict(list)
    for c in await db.scalars(
        select(Component).where(
            Component.kind == ComponentKind.CONTAINER.value, Component.present.is_(True)
        )
    ):
        containers[c.stack_id].append(c)
    return {sid: stack_health(service_containers(cs)) for sid, cs in containers.items()}


async def stack_history(db: AsyncSession, now: datetime) -> dict[UUID, list[dict[str, Any]]]:
    """What happened to the backups of each stack in the last :data:`HISTORY`, oldest first:
    ``{at, outcome, round, reason, operation_id}``. ``outcome`` is the final state of the
    backup, or ``incomplete`` for a copy with files that could not be read. A backup still
    running is left out.

    A stack passed over by a round has no operation: it comes from the run's items. A run that
    never started has no items either: it counts for the stacks now in the round that were
    already in it at the time (a stack that left the round since is not known any more)."""
    since = now - HISTORY
    names = {sid: name for sid, name in await db.execute(select(Schedule.id, Schedule.name))}
    out: dict[UUID, list[dict[str, Any]]] = defaultdict(list)

    def add(
        stack_id: UUID | None,
        at: datetime,
        outcome: str,
        schedule_id: UUID | None,
        reason: str | None,
        operation_id: UUID | None = None,
    ) -> None:
        if stack_id is None:  # left out by the queries already
            return
        out[stack_id].append(
            {
                "at": at,
                "outcome": outcome,
                "round": names.get(schedule_id) if schedule_id is not None else None,
                "reason": reason,
                "operation_id": operation_id,
            }
        )

    open_states = [s.value for s in OperationStatus.open()]
    for (
        op_id,
        stack_id,
        status,
        reason,
        schedule_id,
        started,
        created,
        complete,
    ) in await db.execute(
        select(
            Operation.id,
            Operation.stack_id,
            Operation.status,
            Operation.failure_reason,
            Operation.schedule_id,
            Operation.started_at,
            Operation.created_at,
            BackupCopy.complete,
        )
        .outerjoin(BackupCopy, BackupCopy.operation_id == Operation.id)
        .where(
            Operation.type == TYPE_BACKUP,
            Operation.stack_id.is_not(None),
            Operation.status.not_in(open_states),
            Operation.created_at >= since,
        )
    ):
        partial = status == OperationStatus.SUCCEEDED.value and complete is False
        outcome = "incomplete" if partial else status
        add(stack_id, started or created, outcome, schedule_id, reason, op_id)
    for stack_id, state, reason, schedule_id, at in await db.execute(
        select(
            ScheduleRunItem.stack_id,
            ScheduleRunItem.state,
            ScheduleRunItem.reason,
            ScheduleRun.schedule_id,
            ScheduleRun.planned_at,
        )
        .join(ScheduleRun, ScheduleRun.id == ScheduleRunItem.run_id)
        .where(
            ScheduleRunItem.stack_id.is_not(None),
            ScheduleRunItem.operation_id.is_(None),
            ScheduleRunItem.first_operation_id.is_(None),
            ScheduleRunItem.state.in_(_ENDED_WITHOUT_OPERATION),
            ScheduleRun.planned_at >= since,
        )
    ):
        add(stack_id, at, state, schedule_id, reason)
    for stack_id, reason, schedule_id, at in await db.execute(
        select(
            ScheduleItem.stack_id,
            ScheduleRun.reason,
            ScheduleRun.schedule_id,
            ScheduleRun.planned_at,
        )
        .join(ScheduleRun, ScheduleRun.schedule_id == ScheduleItem.schedule_id)
        .where(
            ScheduleRun.status == RunStatus.SKIPPED.value,
            ScheduleRun.planned_at >= since,
            ScheduleItem.created_at <= ScheduleRun.planned_at,
            ~exists().where(ScheduleRunItem.run_id == ScheduleRun.id),
        )
    ):
        add(stack_id, at, RunStatus.SKIPPED.value, schedule_id, reason)
    for events in out.values():
        events.sort(key=lambda e: e["at"])
    return out


async def next_rounds(db: AsyncSession, now: datetime) -> list[dict[str, Any]]:
    """The enabled rounds by their next run, with how many stacks each has."""
    counts = {
        sid: int(n)
        for sid, n in await db.execute(
            select(ScheduleItem.schedule_id, func.count()).group_by(ScheduleItem.schedule_id)
        )
    }
    out = []
    for s in await db.scalars(
        select(Schedule).where(Schedule.enabled.is_(True), Schedule.deleted_at.is_(None))
    ):
        at = next_run(s, now)
        if at is not None:
            out.append({"id": s.id, "name": s.name, "at": at, "stacks": counts.get(s.id, 0)})
    return sorted(out, key=lambda r: (r["at"], r["name"]))


async def last_round(db: AsyncSession) -> dict[str, Any] | None:
    """The newest run that is not running (a skipped run included), by end time: the latest
    outcome known. None before the first run."""
    ended = func.coalesce(ScheduleRun.finished_at, ScheduleRun.planned_at)
    row = (
        await db.execute(
            select(ScheduleRun, Schedule.name, Schedule.deleted_at)
            .join(Schedule, Schedule.id == ScheduleRun.schedule_id)
            .where(ScheduleRun.status != RunStatus.RUNNING.value)
            .order_by(ended.desc(), ScheduleRun.created_at.desc(), ScheduleRun.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    run, name, deleted_at = row
    return {
        "id": run.id,
        "schedule_id": run.schedule_id,
        "schedule_deleted": deleted_at is not None,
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
    healths = await stack_healths(db)
    history = await stack_history(db, now)
    node_count, unreachable = await nodes_unreachable(db, hub, now)
    return {
        "generated_at": now,
        "last_round": await last_round(db),
        "next_rounds": await next_rounds(db, now),
        "stacks_total": len(stacks),
        "stacks": [
            {
                **_stack_out(s),
                "kind": s.kind,
                "health": healths.get(s.id, "unknown"),
                "scheduled": s.scheduled,
                "without_recent_copy": s.without_recent_copy,
                "last_copy_bytes": s.last_copy_bytes,
                "next_run_at": s.next_run_at,
                "history": history.get(s.id, []),
            }
            for s in stacks
        ],
        "stacks_without_recent_copy": [_stack_out(s) for s in stacks if s.without_recent_copy],
        "stacks_unscheduled": [_stack_out(s) for s in stacks if not s.scheduled],
        "nodes_total": node_count,
        "nodes_unreachable": unreachable,
        "destinations": await destinations(db),
        "alerts": await open_alerts(db),
        "maintenance": await overview_counts(db, now),
        "migrations": await migrations(db, now),
    }


async def migrations(db: AsyncSession, now: datetime) -> dict[str, list[dict[str, Any]]]:
    """Phase 2: open migrations, grouped for the overview card: waiting for the user's
    confirmation (``pending``), with a stretch running (``running``), needing a decision
    (``attention``: rolled back, rollback failed, ready, pre-copied)."""
    from ferryway_central.db.models import Node, Stack
    from ferryway_central.db.models_migration import FINAL_STATES, MigrationState, StackMigration
    from ferryway_central.migration.plan import waiting_days

    s = MigrationState
    running = {
        s.CHECKING.value,
        s.SWITCH_CHECKING.value,
        s.PRECOPYING.value,
        s.SWITCHING.value,
        s.ROLLING_BACK.value,
        s.RETURNING.value,
        s.CLEANING.value,
    }
    out: dict[str, list[dict[str, Any]]] = {"pending": [], "running": [], "attention": []}
    for mig in await db.scalars(
        select(StackMigration)
        .where(StackMigration.state.notin_(FINAL_STATES))
        .order_by(StackMigration.created_at)
    ):
        stack = await db.get(Stack, mig.stack_id)
        origin = await db.get(Node, mig.origin_node_id)
        target = await db.get(Node, mig.target_node_id)
        card = {
            "id": mig.id,
            "stack_id": mig.stack_id,
            "stack_name": stack.name if stack else None,
            "from_node_name": origin.name if origin else None,
            "to_node_name": target.name if target else None,
            "state": mig.state,
            "since": mig.switched_at or mig.updated_at,
            "waiting_days": waiting_days(mig.state, mig.switched_at, now),
            "percent": None,
        }
        if mig.state == s.PENDING_CONFIRMATION.value:
            out["pending"].append(card)
        elif mig.state in running:
            out["running"].append(card)
        else:
            out["attention"].append(card)
    return out
