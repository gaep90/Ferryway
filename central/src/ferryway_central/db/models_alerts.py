"""ORM models of stage 7: alerts, per-user read state, notification channels, deliveries.

Imported by :mod:`ferryway_central.db` so that :data:`~ferryway_central.db.models.Base`'s
metadata always holds these tables. ``AlertChannel.config`` is encrypted (the whole parameter
set, see :mod:`ferryway_central.notify.channels`) and never appears in API schemas.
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
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Entity, _in
from ferryway_central.notify.events import Severity


class AlertStatus(enum.StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class ChannelKind(enum.StrEnum):
    TELEGRAM = "telegram"
    WEBHOOK = "webhook"
    EMAIL = "email"


class DeliveryKind(enum.StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class DeliveryStatus(enum.StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Alert(Entity):
    """An alert. ``key`` names the subject of a lasting event (``node:<id>``...); at most one
    open alert per ``(event, key)`` (partial unique index). ``params`` holds safe values only
    (names, ids, times, counts): never definitions, variables, passwords or log lines."""

    __tablename__ = "alerts"
    __table_args__ = (
        CheckConstraint(_in("status", AlertStatus), name="status"),
        CheckConstraint(_in("severity", Severity), name="severity"),
        Index(
            "uq_alerts_event_key_open",
            "event",
            "key",
            unique=True,
            sqlite_where=text("status = 'open'"),
            postgresql_where=text("status = 'open'"),
        ),
        Index("ix_alerts_status_created_at", "status", "created_at"),
    )

    event: Mapped[str] = mapped_column(String(64))
    severity: Mapped[str] = mapped_column(String(16))
    key: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default=AlertStatus.OPEN.value)
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    node_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("nodes.id", ondelete="SET NULL"), index=True
    )
    stack_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("stacks.id", ondelete="SET NULL"), index=True
    )
    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("operations.id", ondelete="SET NULL"), index=True
    )
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(index=True)
    closed_by: Mapped[str | None] = mapped_column(String(64))  # "system", "gone" or a user id


class AlertRead(Entity):
    """A user has read an alert (no row: unread)."""

    __tablename__ = "alert_reads"
    __table_args__ = (UniqueConstraint("alert_id", "user_id"),)

    alert_id: Mapped[UUID] = mapped_column(ForeignKey("alerts.id", ondelete="CASCADE"))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


class AlertChannel(Entity):
    """An external notification channel. ``config`` is the sealed parameter set; ``summary``
    holds the values that may be shown (never a token, header value, secret or URL path)."""

    __tablename__ = "alert_channels"
    __table_args__ = (
        CheckConstraint(_in("kind", ChannelKind), name="kind"),
        CheckConstraint(_in("min_severity", Severity), name="min_severity"),
    )

    name: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    language: Mapped[str] = mapped_column(String(8))
    min_severity: Mapped[str] = mapped_column(String(16), default=Severity.MEDIUM.value)
    events: Mapped[list[str] | None] = mapped_column(JSON)  # None: every event
    config: Mapped[bytes] = mapped_column(LargeBinary)  # encrypted
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_sent_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(64))
    last_error_at: Mapped[datetime | None]


class AlertDelivery(Entity):
    """One message of an alert to one channel. ``last_error`` is a fixed code."""

    __tablename__ = "alert_deliveries"
    __table_args__ = (
        CheckConstraint(_in("kind", DeliveryKind), name="kind"),
        CheckConstraint(_in("status", DeliveryStatus), name="status"),
        Index("ix_alert_deliveries_status_next_attempt_at", "status", "next_attempt_at"),
    )

    alert_id: Mapped[UUID] = mapped_column(ForeignKey("alerts.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[UUID] = mapped_column(
        ForeignKey("alert_channels.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default=DeliveryStatus.PENDING.value)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_error: Mapped[str | None] = mapped_column(String(64))
    sent_at: Mapped[datetime | None]
