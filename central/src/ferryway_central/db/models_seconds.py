"""The second destination of a stack (phase 3, revision ``0019``;
docs/dev/phase3-second-destination-design.md): chosen per stack (owner decision of 28 Dec), fed by
the central. The copies there are ``backup_copies`` rows with ``origin_copy_id``."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Base


class StackSecondDestination(Base):
    __tablename__ = "stack_second_destinations"

    stack_id: Mapped[UUID] = mapped_column(
        ForeignKey("stacks.id", ondelete="CASCADE"), primary_key=True
    )
    destination_id: Mapped[UUID] = mapped_column(
        ForeignKey("destinations.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_success_at: Mapped[datetime | None]
    last_failure_at: Mapped[datetime | None]
    last_reason: Mapped[str | None] = mapped_column(String(64))
    failures: Mapped[int] = mapped_column(Integer, default=0)
    """Failures in a row; 0 after a success."""
    next_try_at: Mapped[datetime | None]
