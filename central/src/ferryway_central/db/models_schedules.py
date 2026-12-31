"""ORM models of stage 8: backup rounds (schedules), their stacks, and their runs.

A round (``schedules``) backs up an ordered list of stacks at a local time on some days of the
week. Each time it runs, a ``schedule_runs`` row records the run; its stacks are grouped by node
into lanes (``schedule_run_lanes``), and each stack of the run is a ``schedule_run_items`` row
that follows its stage 6 backup operation. The ping URLs are secrets: sealed with the
db-secrets key (associated data ``schedules:<column>:<id>``) and never returned.
"""

import enum
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, validates

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Base, Entity, _in


class RunTrigger(enum.StrEnum):
    SCHEDULED = "scheduled"
    MANUAL = "manual"


class RunStatus(enum.StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class LaneState(enum.StrEnum):
    WAITING = "waiting"
    ACTIVE = "active"
    DONE = "done"
    SKIPPED = "skipped"


class ItemState(enum.StrEnum):
    PENDING = "pending"
    HANDING_OVER = "handing_over"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class PingKind(enum.StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"


class PingStatus(enum.StrEnum):
    NONE = "none"
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    EXPIRED = "expired"


class Schedule(Entity):
    """A backup round. ``name`` is unique among rounds that are not deleted, without regard to
    case (``name_key``, the casefolded name, set by the validator). ``weekdays`` is a
    sorted list of day numbers (Monday is 0). ``time_zone`` is the resolved IANA name.
    ``active_since``: the round never fires for a time before it (set at creation, at enable
    and when time, days or zone change). ``next_run_at`` is a cache for listings."""

    __tablename__ = "schedules"
    __table_args__ = (
        Index(
            "uq_schedules_name_live",
            "name_key",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(300))
    """Casefolded ``name`` (at most 3 characters per character), for the unique index."""
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    at_time: Mapped[str] = mapped_column(String(5))
    weekdays: Mapped[list[int]] = mapped_column(JSON)
    time_zone: Mapped[str] = mapped_column(String(64))
    ping_success_url: Mapped[bytes | None] = mapped_column(LargeBinary)  # sealed
    ping_failure_url: Mapped[bytes | None] = mapped_column(LargeBinary)  # sealed
    ping_success_hint: Mapped[str | None] = mapped_column(String(300))
    ping_failure_hint: Mapped[str | None] = mapped_column(String(300))
    active_since: Mapped[datetime]
    next_run_at: Mapped[datetime | None]
    created_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    deleted_at: Mapped[datetime | None]

    @staticmethod
    def key_for(name: str) -> str:
        """Lookup key of a round name (``Schedule.name_key == Schedule.key_for(x)``)."""
        return name.casefold()

    @validates("name")
    def _set_key(self, _key: str, value: str) -> str:
        self.name_key = self.key_for(value)
        return value


class ScheduleItem(Entity):
    """A stack of a round, at ``position`` (0..n-1). A stack appears once per round."""

    __tablename__ = "schedule_items"
    __table_args__ = (UniqueConstraint("schedule_id", "stack_id"),)

    schedule_id: Mapped[UUID] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE"), index=True
    )
    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)


class ScheduleScope(Base):
    """What a schedule covers beyond its list of stacks; no row: only the listed stacks, each on
    its own destination. A table of its own, so that ``schedules`` is not rebuilt on SQLite."""

    __tablename__ = "schedule_scopes"

    schedule_id: Mapped[UUID] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE"), primary_key=True
    )
    node_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("nodes.id", ondelete="SET NULL"), index=True
    )
    """The whole node: a stack found there later joins the schedule by itself."""
    destination_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("destinations.id", ondelete="RESTRICT"), index=True
    )
    """Every copy of the schedule goes here; None: the destination of each stack."""


class ScheduleExclusion(Base):
    """A stack left out of a schedule that covers its node; ``reason`` as in
    ``schedule.members``."""

    __tablename__ = "schedule_exclusions"

    schedule_id: Mapped[UUID] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE"), primary_key=True
    )
    stack_id: Mapped[UUID] = mapped_column(
        ForeignKey("stacks.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    reason: Mapped[str] = mapped_column(String(16))


class ScheduleRun(Entity):
    """One run of a round. ``trigger_kind`` is ``scheduled`` or ``manual``; ``planned_at`` is
    the round time (UTC) or, for a manual run, the request time. ``reason`` is set on runs
    recorded as skipped (``central_off``, ``central_stalled``, ``recovery_hold``,
    ``start_failed``). The counts
    are written when the run closes. ``ping_error`` is a fixed code, never a URL."""

    __tablename__ = "schedule_runs"
    __table_args__ = (
        CheckConstraint(_in("trigger_kind", RunTrigger), name="trigger_kind"),
        CheckConstraint(_in("status", RunStatus), name="status"),
        CheckConstraint(_in("ping_status", PingStatus), name="ping_status"),
        Index(
            "uq_schedule_runs_planned",
            "schedule_id",
            "planned_at",
            unique=True,
            sqlite_where=text("trigger_kind = 'scheduled'"),
            postgresql_where=text("trigger_kind = 'scheduled'"),
        ),
        Index("ix_schedule_runs_status", "status"),
    )

    schedule_id: Mapped[UUID] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE"), index=True
    )
    trigger_kind: Mapped[str] = mapped_column(String(16))
    planned_at: Mapped[datetime]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(32))
    requested_by: Mapped[str] = mapped_column(String(64))
    max_parallel_nodes: Mapped[int] = mapped_column(Integer)
    cancel_requested_at: Mapped[datetime | None]
    interrupted_at: Mapped[datetime | None]
    count_succeeded: Mapped[int] = mapped_column(Integer, default=0)
    count_failed: Mapped[int] = mapped_column(Integer, default=0)
    count_skipped: Mapped[int] = mapped_column(Integer, default=0)
    count_cancelled: Mapped[int] = mapped_column(Integer, default=0)
    count_unknown: Mapped[int] = mapped_column(Integer, default=0)
    ping_kind: Mapped[str | None] = mapped_column(String(16))
    ping_status: Mapped[str] = mapped_column(String(16), default=PingStatus.NONE.value)
    ping_error: Mapped[str | None] = mapped_column(String(64))
    ping_attempts: Mapped[int] = mapped_column(Integer, default=0)
    ping_at: Mapped[datetime | None]
    hooks_done_at: Mapped[datetime | None]


class ScheduleRunLane(Entity):
    """The stacks of one node in a run: handed over one at a time, in round order."""

    __tablename__ = "schedule_run_lanes"
    __table_args__ = (
        CheckConstraint(_in("state", LaneState), name="state"),
        UniqueConstraint("run_id", "node_id"),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("schedule_runs.id", ondelete="CASCADE"))
    node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"))
    node_name: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), default=LaneState.WAITING.value)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class ScheduleRunItem(Entity):
    """A stack of a run, mirroring its stage 6 operation. ``reason`` is a fixed code.
    ``first_operation_id`` keeps the original operation when a stale-lock retry is followed.
    ``unknown_since`` starts the 60-minute bound of an item whose outcome is unknown; ``late``
    marks a result that arrived after the run closed."""

    __tablename__ = "schedule_run_items"
    __table_args__ = (
        CheckConstraint(_in("state", ItemState), name="state"),
        # Every tick looks for open items of closed runs (late results): by state first.
        Index("ix_schedule_run_items_state_run", "state", "run_id"),
    )

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("schedule_runs.id", ondelete="CASCADE"), index=True
    )
    lane_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("schedule_run_lanes.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer)
    stack_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("stacks.id", ondelete="SET NULL"), index=True
    )
    stack_name: Mapped[str] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(16), default=ItemState.PENDING.value)
    reason: Mapped[str | None] = mapped_column(String(64))
    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("operations.id", ondelete="SET NULL"), index=True
    )
    first_operation_id: Mapped[UUID | None]
    handed_over_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    unknown_since: Mapped[datetime | None]
    duration_s: Mapped[int | None] = mapped_column(Integer)
    downtime_s: Mapped[int | None] = mapped_column(Integer)
    complete: Mapped[bool | None] = mapped_column(Boolean)
    late: Mapped[bool] = mapped_column(Boolean, default=False)
