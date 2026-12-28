"""ORM model of the backup of Portainer's configuration (phase 2, revision
``portainer_routes_backup``; docs/dev/phase2-portainer-design.md, Part 2). No column holds a
password."""

import enum
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, BigInteger, Boolean, CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Base, Entity, _in


class PortainerBackupTrigger(enum.StrEnum):
    SCHEDULE = "schedule"
    LATE = "late"
    MANUAL = "manual"


class PortainerBackupStatus(enum.StrEnum):
    OK = "ok"
    UNCHECKED = "unchecked"
    FAILED = "failed"
    FORGOTTEN = "forgotten"


STORED = (PortainerBackupStatus.OK.value, PortainerBackupStatus.UNCHECKED.value)
"""Copies whose snapshot is on the destination."""


class PortainerBackupSettings(Base):
    """When and how long the configuration of an instance is saved."""

    __tablename__ = "portainer_backup_settings"

    instance_id: Mapped[UUID] = mapped_column(
        ForeignKey("portainer_instances.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    at: Mapped[str] = mapped_column(String(5))
    """``HH:MM`` in the installation time zone."""
    weekdays: Mapped[list[int]] = mapped_column(JSON, default=list)
    keep: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    next_run_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


class PortainerBackup(Entity):
    """One snapshot of an instance's configuration on one destination."""

    __tablename__ = "portainer_backups"
    __table_args__ = (
        CheckConstraint(_in("trigger", PortainerBackupTrigger), name="trigger"),
        CheckConstraint(_in("status", PortainerBackupStatus), name="status"),
    )

    instance_id: Mapped[UUID] = mapped_column(index=True)
    """No foreign key: the copies outlive the instance."""
    instance_name: Mapped[str] = mapped_column(String(64))
    portainer_version: Mapped[str | None] = mapped_column(String(64))
    destination_id: Mapped[UUID] = mapped_column(
        ForeignKey("destinations.id", ondelete="CASCADE"), index=True
    )
    snapshot_id: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    run_id: Mapped[UUID | None]
    trigger: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    forgotten_at: Mapped[datetime | None]
