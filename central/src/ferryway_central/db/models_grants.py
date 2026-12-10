"""STAGE 5 STAND-IN (integrator: delete this module and revision ``s6c2`` when stage 5 is
merged, and point :mod:`ferryway_central.backup.grants` at stage 5's grant functions).

The data grant as described by the stage 5 design ("Permission endpoint and data grants"):
a node may reach a repository only while an operation assigned to it runs on that repository.
Same table name and columns as stage 5, so the backup code needs no change after the merge.
"""

import enum
from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.db.models import Entity, _in


class GrantMode(enum.StrEnum):
    WRITE = "write"
    READ = "read"


class GrantEndReason(enum.StrEnum):
    FINISHED = "finished"
    CANCELLED = "cancelled"
    REVOKED = "revoked"
    EXPIRED = "expired"


class DataGrant(Entity):
    __tablename__ = "data_grants"
    __table_args__ = (
        CheckConstraint(_in("mode", GrantMode), name="mode"),
        CheckConstraint(_in("end_reason", GrantEndReason), name="end_reason"),
    )

    operation_id: Mapped[UUID] = mapped_column(index=True)
    node_id: Mapped[UUID] = mapped_column(index=True)
    repository_id: Mapped[UUID] = mapped_column(index=True)
    mode: Mapped[str] = mapped_column(String(8))
    expires_at: Mapped[datetime]
    ended_at: Mapped[datetime | None]
    end_reason: Mapped[str | None] = mapped_column(String(16))
