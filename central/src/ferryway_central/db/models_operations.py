"""ORM models of stage 6: operation steps and logs, resource locks, backup copies.

The stage 4 :class:`~ferryway_central.db.models.Operation` is extended in place (nullable
columns only, see revision ``0005``). ``repository_id`` columns refer to stage 5's
``repositories``; data grants are stage 5's (:mod:`ferryway_central.db.models_destinations`).
"""

import enum
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Base, Entity, Operation, _in


class StepState(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class LockMode(enum.StrEnum):
    SHARED = "shared"
    EXCLUSIVE = "exclusive"


class LockResource(enum.StrEnum):
    NODE = "node"
    REPOSITORY = "repository"


class CopyKind(enum.StrEnum):
    SCHEDULED = "scheduled"
    MANUAL = "manual"
    PRE_RESTORE = "pre_restore"
    MIGRATION = "migration"
    IMAGE = "image"


class CopyStatus(enum.StrEnum):
    OK = "ok"
    META_PENDING = "meta_pending"
    # Stage 9 (retention): only ``ok`` and ``meta_pending`` copies are live.
    FORGET_PENDING = "forget_pending"
    """Chosen for removal; the restic ``forget`` may or may not have run."""
    FORGOTTEN = "forgotten"
    """Both snapshots are gone; the row stays 180 days for the stack's history."""
    MISSING = "missing"
    """The catalog knows it, the repository does not."""


LIVE_COPY_STATES = (CopyStatus.OK.value, CopyStatus.META_PENDING.value)
"""Copy states that count as existing copies (parent choice, copy pickers, comparisons)."""
OLD_COPY_STATES = (*LIVE_COPY_STATES, CopyStatus.MISSING.value, CopyStatus.FORGET_PENDING.value)
"""Copy states that make a stack's copies on an old destination (owner decision of 15 Dec):
live, missing, and chosen for removal by a deletion that stopped halfway (a new run finishes
them)."""


class OperationStep(Base):
    """A step of a long operation (``prepare``, ``stop``, ``copy``, ``start``, ``health``,
    ``metadata``, ``close``). ``message`` is safe text."""

    __tablename__ = "operation_steps"
    __table_args__ = (
        CheckConstraint(_in("state", StepState), name="state"),
        UniqueConstraint("operation_id", "name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey("operations.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(32))
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), default=StepState.PENDING.value)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    message: Mapped[str | None] = mapped_column(String(512))


class OperationLog(Base):
    """A numbered log line of an operation (agent lines from 1; never secrets)."""

    __tablename__ = "operation_logs"
    __table_args__ = (UniqueConstraint("operation_id", "seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_id: Mapped[UUID] = mapped_column(ForeignKey("operations.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(BigInteger)
    at: Mapped[datetime]
    level: Mapped[str] = mapped_column(String(8))
    text: Mapped[str] = mapped_column(String(1024))


class ResourceLock(Base):
    """A lock held by an operation until it reaches a final state (never on a timeout)."""

    __tablename__ = "resource_locks"
    __table_args__ = (
        CheckConstraint(_in("resource_type", LockResource), name="resource_type"),
        CheckConstraint(_in("mode", LockMode), name="mode"),
        UniqueConstraint("resource_type", "resource_id", "operation_id"),
        Index("ix_resource_locks_resource", "resource_type", "resource_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    resource_type: Mapped[str] = mapped_column(String(16))
    resource_id: Mapped[UUID]
    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey("operations.id", ondelete="CASCADE"), index=True
    )
    mode: Mapped[str] = mapped_column(String(16))
    acquired_at: Mapped[datetime] = mapped_column(default=utcnow)


class BackupCopy(Entity):
    """A copy of a stack: the data snapshot written by the node and the metadata snapshot
    written by the central, linked by the ``fw-op`` tag. ``status`` is ``meta_pending`` until
    the metadata snapshot exists."""

    __tablename__ = "backup_copies"
    __table_args__ = (
        CheckConstraint(_in("kind", CopyKind), name="kind"),
        CheckConstraint(_in("status", CopyStatus), name="status"),
        UniqueConstraint("operation_id"),
    )

    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    repository_id: Mapped[UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="RESTRICT"), index=True
    )
    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("operations.id", ondelete="SET NULL")
    )
    """Null once the operation row has expired (copies outlive the operation history)."""
    node_id: Mapped[UUID | None]
    kind: Mapped[str] = mapped_column(String(16))
    data_snapshot_id: Mapped[str] = mapped_column(String(64))
    meta_snapshot_id: Mapped[str | None] = mapped_column(String(64))
    snapshot_time: Mapped[datetime | None]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    data_added_bytes: Mapped[int | None] = mapped_column(BigInteger)
    file_count: Mapped[int | None] = mapped_column(BigInteger)
    duration_s: Mapped[float | None] = mapped_column(Float)
    complete: Mapped[bool] = mapped_column(Boolean, default=True)
    unreadable_count: Mapped[int] = mapped_column(Integer, default=0)
    definition_version_id: Mapped[UUID | None]
    downtime_ms: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default=CopyStatus.META_PENDING.value)
    meta_attempts: Mapped[int] = mapped_column(Integer, default=0)
    meta_error: Mapped[str | None] = mapped_column(String(512))
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    manifest: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # --- stage 9 (retention), revision 0010 ---
    retention_time: Mapped[datetime | None]
    """The instant retention uses: the data snapshot's time, or the operation's start when the
    node's time lies outside the operation's window (warning ``copy_time_mismatch``)."""
    pinned_at: Mapped[datetime | None]
    pinned_by: Mapped[str | None] = mapped_column(String(64))
    pin_note: Mapped[str | None] = mapped_column(String(200))
    retention_reasons: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    """``[{rule, period}]`` from the last plan that kept the copy."""
    retention_at: Mapped[datetime | None]
    forget_requested_at: Mapped[datetime | None]
    forgotten_at: Mapped[datetime | None]
    forget_operation_id: Mapped[UUID | None]
    warnings: Mapped[list[str] | None] = mapped_column(JSON)
    """Stage 9 warning codes: ``copy_time_mismatch``, ``meta_missing``."""
    restore_id: Mapped[UUID | None]
    """The restore whose safety copy this is (``pre_restore``; stage 10)."""
    definition_only: Mapped[bool] = mapped_column(Boolean, default=False)
    """A stack with nothing to copy (owner decision of 11 Dec): the data snapshot is an empty
    one the central wrote itself, the metadata snapshot holds the definition. Never a parent
    of a data copy; restored as a whole stack only."""
    # --- phase 2 (migration), revision ``stack_migrations`` ---
    migration_id: Mapped[UUID | None]
    """The migration that made this copy (pre-copy, final copy, copy before a return, images)."""
    hot: Mapped[bool] = mapped_column(Boolean, default=False)
    """A hot copy of a pre-copy (kind ``migration`` only): never a regular copy, never a
    parent of a backup, kept only while its migration is open."""
    image_refs: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    """Kind ``image``: ``[{reference, image_id, tar_bytes, sha256}]``."""
    # --- phase 3 (second destination), revision ``0019`` ---
    origin_copy_id: Mapped[UUID | None] = mapped_column(index=True)
    """Set on the copy of a copy, in the stack's second repository: the copy it was made from
    (no foreign key: it may outlive it). Always null in the main repository."""


Index(
    "uq_backup_copies_repository_snapshot",
    BackupCopy.repository_id,
    BackupCopy.data_snapshot_id,
    unique=True,
)
"""One copy per data snapshot in a repository (revision ``0008``). The result handler checks
it first under the repository lock (warning ``snapshot_reused``); retention forgets by
snapshot id, so two copies of one id would lose each other's data."""

_LIVE_COPY = "status IN ('ok', 'meta_pending')"

Index(
    "ix_backup_copies_live",
    BackupCopy.repository_id,
    BackupCopy.retention_time,
    sqlite_where=text(_LIVE_COPY),
    postgresql_where=text(_LIVE_COPY),
)
"""Live copies of a repository by retention time (stage 9 forget step)."""

_OPEN_BACKUP = "type = 'backup' AND status IN ('pending', 'sent', 'running', 'unknown')"

Index(
    "uq_operations_open_backup",
    Operation.stack_id,
    unique=True,
    sqlite_where=text(_OPEN_BACKUP),
    postgresql_where=text(_OPEN_BACKUP),
)
"""At most one open backup per stack (revision ``0006``): two concurrent requests cannot
both queue one (the second gets ``backup_already_queued``)."""
