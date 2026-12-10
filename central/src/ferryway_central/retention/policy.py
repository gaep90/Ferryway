"""Retention policy: which copies of one stack to keep and which to forget.

Pure and deterministic: no database, no clock, no I/O. The caller passes the catalog records of
ONE stack in ONE repository (the same rules apply on secondary destinations, one call each) and
gets back the copies to keep, with every reason, and the copies to forget.

Rules (the specification, section on retention, and the owner decisions of 1 and 10 Dec):

- ``daily`` / ``weekly`` / ``monthly`` count periods THAT HAVE a copy, newest first: "7 daily" is
  the 7 most recent local days with at least one copy, not the last 7 calendar days. Weeks are
  ISO weeks (Monday to Sunday, ISO week-year), months are calendar months. Periods are computed
  in the installation time zone; ``now`` plays no part in them.
- The copy kept for a period is the LAST complete copy of that period (by UTC instant, then id).
  An incomplete copy represents a period only when the period has no complete copy.
- The last successful copy of the stack is never forgotten: the newest complete copy, or the
  newest copy at all when none is complete.
- Pinned copies are kept until someone unpins them.
- Copies made before a restore are kept for 14 days after their creation.
- Migration copies are kept while their migration waits for confirmation.
- Hot pre-copies of a migration never count for the periods nor as the last successful copy; they
  are kept only while their migration waits for confirmation.
- Copies the catalog does not know are not input here: they are never counted nor forgotten.

Every input copy ends up in exactly one of ``keep`` and ``forget``.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import StrEnum

PRE_RESTORE_KEEP = timedelta(days=14)
"""How long a copy made before a restore is kept, from its creation."""

MAX_PERIODS = 10_000
"""Upper bound for each of daily, weekly and monthly (guards against absurd settings)."""


class CopyKind(StrEnum):
    """Why a copy was made (the copy types listed in the specification, except image copies)."""

    SCHEDULED = "scheduled"
    MANUAL = "manual"
    PRE_RESTORE = "pre_restore"
    MIGRATION = "migration"


class Rule(StrEnum):
    """Why a copy is kept."""

    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    LAST_SUCCESSFUL = "last_successful"
    PINNED = "pinned"
    PRE_RESTORE = "pre_restore"
    MIGRATION_PENDING = "migration_pending"


@dataclass(frozen=True, slots=True)
class CopyRecord:
    """One catalog copy of the stack.

    ``hot`` marks a hot pre-copy of a migration (only valid with kind ``migration``).
    ``migration_pending`` is True while the migration that made the copy waits for the user's
    confirmation; the caller resolves it from the migration state.
    """

    id: str
    created_at: datetime
    kind: CopyKind = CopyKind.SCHEDULED
    complete: bool = True
    pinned: bool = False
    hot: bool = False
    migration_pending: bool = False


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Per-stack retention settings; the defaults are the owner decision of 1 Dec."""

    daily: int = 7
    weekly: int = 4
    monthly: int = 6

    def __post_init__(self) -> None:
        for name in ("daily", "weekly", "monthly"):
            value = getattr(self, name)
            # bool is an int subclass: reject it explicitly.
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an int")
            if not 0 <= value <= MAX_PERIODS:
                raise ValueError(f"{name} must be between 0 and {MAX_PERIODS}")


@dataclass(frozen=True, slots=True, order=True)
class KeepReason:
    """A rule that keeps a copy. ``period`` names the day ("2026-12-10"), ISO week ("2026-W50")
    or month ("2026-12") for the period rules, and is None for the others."""

    rule: Rule
    period: str | None = None


@dataclass(frozen=True, slots=True)
class KeptCopy:
    id: str
    reasons: tuple[KeepReason, ...]


@dataclass(frozen=True, slots=True)
class RetentionPlan:
    """``keep``: newest first, reasons in rule order. ``forget``: ids, oldest first."""

    keep: tuple[KeptCopy, ...]
    forget: tuple[str, ...]

    @property
    def kept_ids(self) -> frozenset[str]:
        return frozenset(k.id for k in self.keep)

    def reasons(self, copy_id: str) -> tuple[KeepReason, ...]:
        """Reasons for a kept copy; empty when the copy is forgotten or unknown."""
        for kept in self.keep:
            if kept.id == copy_id:
                return kept.reasons
        return ()


_RULE_ORDER = {rule: index for index, rule in enumerate(Rule)}


def _order_key(copy: CopyRecord) -> tuple[datetime, str]:
    return (copy.created_at, copy.id)


def _validate(copies: list[CopyRecord], now: datetime, tz: tzinfo) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if not isinstance(tz, tzinfo):
        # astimezone(None) would silently use the host time zone.
        raise ValueError("tz must be the installation time zone (a tzinfo)")
    seen: set[str] = set()
    for copy in copies:
        if not isinstance(copy.kind, CopyKind):
            raise ValueError(f"copy {copy.id!r}: unsupported kind {copy.kind!r}")
        if copy.created_at.tzinfo is None or copy.created_at.utcoffset() is None:
            raise ValueError(f"copy {copy.id!r}: created_at must be timezone-aware")
        if copy.hot and copy.kind is not CopyKind.MIGRATION:
            raise ValueError(f"copy {copy.id!r}: only migration copies can be hot pre-copies")
        if copy.id in seen:
            raise ValueError(f"duplicate copy id {copy.id!r}")
        seen.add(copy.id)


def _day(local: date) -> str:
    return local.isoformat()


def _week(local: date) -> str:
    iso = local.isocalendar()
    return f"{iso.year:04d}-W{iso.week:02d}"


def _month(local: date) -> str:
    return f"{local.year:04d}-{local.month:02d}"


def _period_keeps(
    candidates: list[CopyRecord],
    count: int,
    tz: tzinfo,
    key: Callable[[date], str],
    rule: Rule,
) -> dict[str, KeepReason]:
    """Representatives of the ``count`` most recent periods that have a copy.

    ``candidates`` is sorted oldest first. Period keys sort chronologically as strings, and
    every key is computed from a local date, so the order of keys is the order of periods.
    """
    best: dict[str, CopyRecord] = {}
    for copy in candidates:  # oldest first: a later copy replaces an earlier one...
        period = key(copy.created_at.astimezone(tz).date())
        current = best.get(period)
        # ...unless it would replace a complete copy with an incomplete one.
        if current is None or copy.complete or not current.complete:
            best[period] = copy
    recent = sorted(best, reverse=True)[:count]
    return {best[period].id: KeepReason(rule, period) for period in recent}


def plan_retention(
    copies: Iterable[CopyRecord],
    policy: RetentionPolicy,
    *,
    now: datetime,
    tz: tzinfo,
) -> RetentionPlan:
    """Decide which ``copies`` of one stack to keep and which to forget (see the module doc).

    ``now`` is used only for the 14 days of pre-restore copies (elapsed time, 14 x 24 h). ``tz`` is
    the installation time zone (a ``zoneinfo.ZoneInfo``). Datetimes may carry any zone; they are
    compared as instants. Raises ValueError on naive datetimes, a missing ``tz``, duplicate ids, a
    hot copy that is not a migration copy, or an unsupported kind.
    """
    given = list(copies)
    _validate(given, now, tz)  # before sorting: a naive datetime must not reach a comparison
    # Work in UTC. Aware datetimes that share one tzinfo compare and add by wall clock, ignoring
    # fold: two copies in the repeated hour of a DST change would sort wrongly, and the 14 days
    # would be calendar days, not 14 x 24 h.
    now = now.astimezone(UTC)
    items = sorted(
        (replace(copy, created_at=copy.created_at.astimezone(UTC)) for copy in given),
        key=_order_key,
    )

    reasons: dict[str, set[KeepReason]] = {copy.id: set() for copy in items}
    counting = [copy for copy in items if not copy.hot]

    for count, key, rule in (
        (policy.daily, _day, Rule.DAILY),
        (policy.weekly, _week, Rule.WEEKLY),
        (policy.monthly, _month, Rule.MONTHLY),
    ):
        for copy_id, reason in _period_keeps(counting, count, tz, key, rule).items():
            reasons[copy_id].add(reason)

    if counting:
        complete = [copy for copy in counting if copy.complete]
        last = (complete or counting)[-1]
        reasons[last.id].add(KeepReason(Rule.LAST_SUCCESSFUL))

    for copy in items:
        if copy.pinned:
            reasons[copy.id].add(KeepReason(Rule.PINNED))
        if copy.kind is CopyKind.PRE_RESTORE and now < copy.created_at + PRE_RESTORE_KEEP:
            reasons[copy.id].add(KeepReason(Rule.PRE_RESTORE))
        if copy.kind is CopyKind.MIGRATION and copy.migration_pending:
            reasons[copy.id].add(KeepReason(Rule.MIGRATION_PENDING))

    def reason_order(reason: KeepReason) -> tuple[int, str]:
        return (_RULE_ORDER[reason.rule], reason.period or "")

    keep = tuple(
        KeptCopy(copy.id, tuple(sorted(reasons[copy.id], key=reason_order)))
        for copy in reversed(items)
        if reasons[copy.id]
    )
    forget = tuple(copy.id for copy in items if not reasons[copy.id])
    return RetentionPlan(keep=keep, forget=forget)
