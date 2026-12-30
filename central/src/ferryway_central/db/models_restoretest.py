"""ORM model of the automatic restore test (phase 3, revision ``0017``;
docs/dev/phase3-restore-test-design.md). Operations expire after 180 days: the date of the last
tested restore must not, so it has its own table."""

import enum
from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.db.models import Entity, _in


class RestoreTestOutcome(enum.StrEnum):
    OPEN = "open"
    PASSED = "passed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NOT_RUN = "not_run"
    """It never started, or its outcome is lost: nothing is known about the copy."""


class RestoreTest(Entity):
    __tablename__ = "restore_tests"
    __table_args__ = (
        CheckConstraint(_in("outcome", RestoreTestOutcome), name="outcome"),
        Index(
            "uq_restore_tests_open",
            "stack_id",
            unique=True,
            sqlite_where=text("outcome = 'open'"),
            postgresql_where=text("outcome = 'open'"),
        ),
    )

    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    copy_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("backup_copies.id", ondelete="SET NULL")
    )
    copy_time: Mapped[datetime]
    """When the copy was made; stays when the copy is gone."""
    node_id: Mapped[UUID]
    """Where it runs: the stack's node or the test node (no foreign key: it is history)."""
    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("operations.id", ondelete="SET NULL"), index=True
    )
    requested_by: Mapped[str] = mapped_column(String(64))
    """``system`` for the automatic test, else the user id."""
    outcome: Mapped[str] = mapped_column(String(16), default=RestoreTestOutcome.OPEN.value)
    reason: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    files: Mapped[int | None] = mapped_column(BigInteger)
    bytes: Mapped[int | None] = mapped_column(BigInteger)
