"""From catalog rows to the retention plan (:func:`ferryway_central.retention.plan_retention`).

Used by the forget step and, with the very same function, by the API preview, so what the page
shows is what the next cleanup does (stage 9 tests: preview equal to the applied plan).

- Input: the live copies (``ok``, ``meta_pending``) of one repository, except image copies
  (the retention module has no such kind; phase 2).
- The time is ``retention_time`` (:func:`retention_time`): the data snapshot's time, unless it
  lies outside the operation's window on the central's clock (sent - 1 h, result + 1 h); then the
  operation's start, with the warning ``copy_time_mismatch``. A forged time moves a copy by
  about an hour at most.
- A copy in use (a restore that started, stage 10) enters the plan as pinned; its stored reason
  says ``in_use``.
- ``meta_pending`` copies are counted but never forgotten in that run (``deferred``).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import settings_store
from ferryway_central.db.models import Operation
from ferryway_central.db.models_maintenance import RetentionPolicyRow
from ferryway_central.db.models_operations import (
    LIVE_COPY_STATES,
    BackupCopy,
    CopyKind,
    CopyStatus,
)
from ferryway_central.maintenance.settings import RETENTION_DEFAULT, PolicyCounts
from ferryway_central.retention import (
    PRE_RESTORE_KEEP,
    CopyRecord,
    RetentionPlan,
    Rule,
    plan_retention,
)
from ferryway_central.retention import CopyKind as PlanKind

TIME_TOLERANCE = timedelta(hours=1)
CLOCK_GUARD = timedelta(minutes=10)
TIME_MISMATCH = "copy_time_mismatch"
META_MISSING = "meta_missing"
IN_USE = "in_use"
PROTECTED_RULES = frozenset({Rule.MOST_RECENT, Rule.LAST_SUCCESSFUL, Rule.LAST_WITH_DATA})
_PLAN_KINDS = {k.value: k for k in PlanKind}


async def installation_zone(db: AsyncSession) -> ZoneInfo:
    name = await settings_store.get(db, settings_store.TIMEZONE)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


async def stack_policy(db: AsyncSession, stack_id: UUID) -> tuple[PolicyCounts, str]:
    """The stack's own counts (``stack``) or the installation default (``default``)."""
    row = await db.get(RetentionPolicyRow, stack_id)
    if row is not None:
        return (
            PolicyCounts(
                keep_last=row.keep_last,
                daily=row.daily,
                weekly=row.weekly,
                monthly=row.monthly,
                yearly=row.yearly,
            ),
            "stack",
        )
    return await settings_store.get(db, RETENTION_DEFAULT), "default"


@dataclass(frozen=True, slots=True)
class OperationWindow:
    """The central-clock times of a backup operation that bound its copy's time."""

    created_at: datetime
    sent_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None


def bounded_time(
    stamp: datetime, arrived: datetime, op: Operation | OperationWindow | None
) -> tuple[datetime, bool]:
    """``stamp`` (the node's time of a copy that reached the central at ``arrived``) when it
    lies inside ``op``'s window on the central's clock, else the operation's start; and
    whether it was replaced. Without the operation, ``stamp`` as is."""
    if op is None:
        return stamp, False
    opened = op.sent_at or op.started_at or op.created_at
    closed = op.finished_at or arrived
    if opened - TIME_TOLERANCE <= stamp <= closed + TIME_TOLERANCE:
        return stamp, False
    return op.started_at or op.sent_at or op.created_at, True


def retention_time(copy: BackupCopy, op: Operation | None) -> tuple[datetime, bool]:
    """The instant retention uses for ``copy`` and whether the node's time was replaced."""
    return bounded_time(copy.snapshot_time or copy.created_at, copy.created_at, op)


async def fill_retention_times(db: AsyncSession, copies: Iterable[BackupCopy]) -> int:
    """Set ``retention_time`` on the copies that have none (caller commits); returns how
    many were set."""
    missing = [c for c in copies if c.retention_time is None]
    if not missing:
        return 0
    op_ids = [c.operation_id for c in missing if c.operation_id is not None]
    ops: dict[UUID, Operation] = {}
    if op_ids:
        ops = {o.id: o for o in await db.scalars(select(Operation).where(Operation.id.in_(op_ids)))}
    for copy in missing:
        op = ops.get(copy.operation_id) if copy.operation_id else None
        when, mismatch = retention_time(copy, op)
        copy.retention_time = when
        if mismatch:
            copy.warnings = sorted({*(copy.warnings or []), TIME_MISMATCH})
    return len(missing)


async def live_copies(db: AsyncSession, repository_id: UUID) -> list[BackupCopy]:
    return list(
        await db.scalars(
            select(BackupCopy).where(
                BackupCopy.repository_id == repository_id,
                BackupCopy.status.in_(LIVE_COPY_STATES),
            )
        )
    )


def record_of(copy: BackupCopy, in_use: bool) -> CopyRecord | None:
    """The plan input for a live copy; None for kinds the plan does not take (image)."""
    kind = _PLAN_KINDS.get(copy.kind)
    if kind is None:
        return None
    assert copy.retention_time is not None
    return CopyRecord(
        id=str(copy.id),
        created_at=copy.retention_time,
        kind=kind,
        complete=copy.complete,
        pinned=copy.pinned or in_use,
        hot=False,
        migration_pending=False,  # phase 2: migrations
        definition_only=bool(copy.definition_only),
    )


@dataclass
class PlanView:
    """The plan of one repository, with what the forget step and the page need."""

    plan: RetentionPlan
    copies: dict[UUID, BackupCopy]
    in_use: set[UUID]
    reasons: dict[UUID, list[dict[str, Any]]] = field(default_factory=dict)
    forget: list[UUID] = field(default_factory=list)
    """Chosen for removal in this run (``meta_pending`` ones are deferred)."""
    deferred: list[tuple[UUID, str]] = field(default_factory=list)

    def state_of(self, copy_id: UUID) -> str:
        if copy_id in self.in_use:
            return "in_use"
        if any(d == copy_id for d, _ in self.deferred):
            return "deferred"
        if copy_id in self.forget:
            return "to_forget"
        return "kept"


def stored_reasons(reasons: Sequence[Any], copy: BackupCopy, in_use: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for reason in reasons:
        rule = reason.rule.value
        if reason.rule is Rule.PINNED and in_use and not copy.pinned:
            rule = IN_USE
        elif reason.rule is Rule.PINNED and in_use:
            out.append({"rule": IN_USE, "period": None})
        entry: dict[str, Any] = {"rule": rule, "period": reason.period}
        if reason.rule is Rule.PRE_RESTORE and copy.retention_time is not None:
            entry["until"] = (copy.retention_time + PRE_RESTORE_KEEP).isoformat()
        out.append(entry)
    return out


def build_plan(
    copies: Sequence[BackupCopy],
    policy: PolicyCounts,
    *,
    now: datetime,
    tz: ZoneInfo,
    in_use: set[UUID],
) -> PlanView:
    """The plan over ``copies`` (live, ``retention_time`` set)."""
    by_id = {c.id: c for c in copies}
    records = [r for c in copies if (r := record_of(c, c.id in in_use)) is not None]
    plan = plan_retention(records, policy.policy(), now=now, tz=tz)
    view = PlanView(plan=plan, copies=by_id, in_use=set(in_use) & set(by_id))
    for kept in plan.keep:
        copy_id = UUID(kept.id)
        view.reasons[copy_id] = stored_reasons(kept.reasons, by_id[copy_id], copy_id in in_use)
    for raw in plan.forget:
        copy_id = UUID(raw)
        if by_id[copy_id].status == CopyStatus.META_PENDING.value:
            view.deferred.append((copy_id, CopyStatus.META_PENDING.value))
        else:
            view.forget.append(copy_id)
    return view


def protected_reason(view: PlanView, copy: BackupCopy) -> str | None:
    """Why a copy may not be deleted by hand: ``copy_pinned``, ``copy_in_use`` or
    ``copy_protected`` (kept as the most recent copy, the last successful copy or the last
    copy with data)."""
    if copy.pinned:
        return "copy_pinned"
    if copy.id in view.in_use:
        return "copy_in_use"
    rules = {r.rule for r in view.plan.reasons(str(copy.id))}
    if rules & PROTECTED_RULES:
        return "copy_protected"
    return None


def newest_time(copies: Iterable[BackupCopy]) -> datetime | None:
    times = [c.retention_time for c in copies if c.retention_time is not None]
    return max(times) if times else None


def clock_behind(copies: Iterable[BackupCopy], now: datetime) -> bool:
    """The clock guard: ``now`` earlier than the newest retention time minus 10 minutes."""
    newest = newest_time(copies)
    return newest is not None and now < newest - CLOCK_GUARD


def plan_kind_ok(kind: str) -> bool:
    return kind in _PLAN_KINDS and kind != CopyKind.IMAGE.value


async def stack_views(
    db: AsyncSession,
    stack_id: UUID,
    *,
    now: datetime,
    in_use_of: "InUseLookup",
    policy: PolicyCounts | None = None,
) -> list[PlanView]:
    """The plans of a stack's repositories with ``policy`` (default: the current one), from
    the catalog only (no restic). ``retention_time`` values missing in the catalog are set on
    the rows (the first time retention sees a copy); they are stored only if the caller
    commits."""
    if policy is None:
        policy, _source = await stack_policy(db, stack_id)
    tz = await installation_zone(db)
    copies = list(
        await db.scalars(
            select(BackupCopy).where(
                BackupCopy.stack_id == stack_id, BackupCopy.status.in_(LIVE_COPY_STATES)
            )
        )
    )
    await fill_retention_times(db, copies)
    by_repo: dict[UUID, list[BackupCopy]] = {}
    for copy in copies:
        by_repo.setdefault(copy.repository_id, []).append(copy)
    views: list[PlanView] = []
    for repository_id, group in sorted(by_repo.items()):
        in_use = await in_use_of.open_copies(db, repository_id)
        views.append(build_plan(group, policy, now=now, tz=tz, in_use=in_use))
    return views


class InUseLookup(Protocol):
    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]: ...
