"""ORM models of stage 9: retention policies, the check state of each repository, unknown
snapshots and maintenance passes (revision ``s9_0001``).

The stage 6 :class:`~ferryway_central.db.models_operations.BackupCopy` and the stage 4
:class:`~ferryway_central.db.models.Operation` get their stage 9 columns in place. No value
here is a secret: hostnames, tags and paths of unknown snapshots are attacker-controlled text,
stored cleaned (:func:`ferryway_central.maintenance.unknown.clean`) and shown as plain text.
"""

import enum
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Base, Entity, _in


class CheckOutcome(enum.StrEnum):
    PASSED = "passed"
    ERRORS = "errors"
    NOT_RUN = "not_run"


class PruneOutcome(enum.StrEnum):
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class PassTrigger(enum.StrEnum):
    WINDOW = "window"
    LATE = "late"
    MANUAL = "manual"


class PassState(enum.StrEnum):
    WAITING_FOR_ROUNDS = "waiting_for_rounds"
    RUNNING = "running"
    DONE = "done"
    INCOMPLETE = "incomplete"


class RetentionPolicyRow(Base):
    """A stack's own retention counts; a stack without a row uses the installation default
    (setting ``retention.default``)."""

    __tablename__ = "retention_policies"

    stack_id: Mapped[UUID] = mapped_column(
        ForeignKey("stacks.id", ondelete="CASCADE"), primary_key=True
    )
    keep_last: Mapped[int] = mapped_column(Integer)
    daily: Mapped[int] = mapped_column(Integer)
    weekly: Mapped[int] = mapped_column(Integer)
    monthly: Mapped[int] = mapped_column(Integer)
    yearly: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(64))


class RepositoryCheckState(Base):
    """Maintenance state of one check target: ``repository:<uuid>`` (a stack's repository) or
    ``catalog:<destination uuid>`` (the stage 11 catalog repository of a destination).
    ``subsets_done`` is a bitmask of the subsets passed in the current cycle (bit n-1 for
    subset n)."""

    __tablename__ = "repository_check_state"
    __table_args__ = (
        CheckConstraint(_in("last_check_outcome", CheckOutcome), name="last_check_outcome"),
        CheckConstraint(_in("last_prune_outcome", PruneOutcome), name="last_prune_outcome"),
    )

    target: Mapped[str] = mapped_column(String(80), primary_key=True)
    repository_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    destination_id: Mapped[UUID] = mapped_column(
        ForeignKey("destinations.id", ondelete="CASCADE"), index=True
    )
    check_subset_next: Mapped[int] = mapped_column(Integer, default=1)
    subsets_done: Mapped[int] = mapped_column(Integer, default=0)
    cycle_started_at: Mapped[datetime | None]
    last_full_read_at: Mapped[datetime | None]
    last_check_at: Mapped[datetime | None]
    last_check_outcome: Mapped[str | None] = mapped_column(String(16))
    last_check_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    last_prune_at: Mapped[datetime | None]
    last_prune_outcome: Mapped[str | None] = mapped_column(String(16))
    last_prune_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    last_forget_at: Mapped[datetime | None]
    unlock_needed: Mapped[bool] = mapped_column(Boolean, default=False)


class UnknownSnapshot(Entity):
    """A snapshot the catalog does not know (specification: an unknown copy raises an alert,
    is never counted and never deleted automatically)."""

    __tablename__ = "unknown_snapshots"
    __table_args__ = (UniqueConstraint("repository_id", "snapshot_id"),)

    repository_id: Mapped[UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    snapshot_id: Mapped[str] = mapped_column(String(64))
    snapshot_time: Mapped[datetime | None]
    hostname: Mapped[str | None] = mapped_column(String(64))
    tags: Mapped[list[str] | None] = mapped_column(JSON)
    paths: Mapped[list[str] | None] = mapped_column(JSON)
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    acknowledged_at: Mapped[datetime | None]
    acknowledged_by: Mapped[str | None] = mapped_column(String(64))
    removed_at: Mapped[datetime | None]
    removed_by: Mapped[str | None] = mapped_column(String(64))
    gone_at: Mapped[datetime | None]


class MaintenancePass(Entity):
    """One run of the maintenance window (or a manual / late one) over every repository."""

    __tablename__ = "maintenance_passes"
    __table_args__ = (
        CheckConstraint(_in("trigger", PassTrigger), name="trigger"),
        CheckConstraint(_in("state", PassState), name="state"),
    )

    trigger: Mapped[str] = mapped_column(String(16))
    window_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    state: Mapped[str] = mapped_column(String(24), default=PassState.WAITING_FOR_ROUNDS.value)
    deadline_at: Mapped[datetime | None]
    total: Mapped[int] = mapped_column(Integer, default=0)
    done: Mapped[int] = mapped_column(Integer, default=0)
    deferred: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    merged_windows: Mapped[int] = mapped_column(Integer, default=0)
    """Windows that came while this pass ran and were merged into it."""
    requested_by: Mapped[str] = mapped_column(String(64), default="system")
    """``system`` for a window or late pass, the administrator's id for "run now"; its
    operations carry the same value."""
