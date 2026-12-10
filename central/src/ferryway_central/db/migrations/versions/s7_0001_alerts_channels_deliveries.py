"""Alerts, per-user read state, notification channels and deliveries (stage 7).

Revision ID: s7_0001
Revises: 0003
Create Date: 2026-12-10
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "s7_0001"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEVERITIES = ("critical", "high", "medium", "low", "info")
OPEN = "status = 'open'"


def _id() -> sa.Column[Any]:
    return sa.Column("id", sa.Uuid(), nullable=False)


def _created() -> sa.Column[Any]:
    return sa.Column("created_at", UTCDateTime(), nullable=False)


def _fk(table: str, column: str, target: str, *, nullable: bool, ondelete: str) -> sa.Column[Any]:
    return sa.Column(
        column,
        sa.Uuid(),
        sa.ForeignKey(
            f"{target}.id", name=op.f(f"fk_{table}_{column}_{target}"), ondelete=ondelete
        ),
        nullable=nullable,
    )


def _check(table: str, name: str, column: str, values: tuple[str, ...]) -> sa.CheckConstraint:
    listed = ", ".join(f"'{v}'" for v in values)
    return sa.CheckConstraint(f"{column} IN ({listed})", name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    op.create_table(
        "alerts",
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("key", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        _fk("alerts", "node_id", "nodes", nullable=True, ondelete="SET NULL"),
        _fk("alerts", "stack_id", "stacks", nullable=True, ondelete="SET NULL"),
        _fk("alerts", "operation_id", "operations", nullable=True, ondelete="SET NULL"),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", UTCDateTime(), nullable=False),
        sa.Column("closed_at", UTCDateTime(), nullable=True),
        sa.Column("closed_by", sa.String(64), nullable=True),
        _id(),
        _created(),
        _check("alerts", "status", "status", ("open", "closed")),
        _check("alerts", "severity", "severity", SEVERITIES),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alerts")),
    )
    op.create_index(op.f("ix_alerts_node_id"), "alerts", ["node_id"])
    op.create_index(op.f("ix_alerts_stack_id"), "alerts", ["stack_id"])
    op.create_index(op.f("ix_alerts_operation_id"), "alerts", ["operation_id"])
    op.create_index(op.f("ix_alerts_closed_at"), "alerts", ["closed_at"])
    op.create_index("ix_alerts_status_created_at", "alerts", ["status", "created_at"])
    op.create_index(
        "uq_alerts_event_key_open",
        "alerts",
        ["event", "key"],
        unique=True,
        sqlite_where=sa.text(OPEN),
        postgresql_where=sa.text(OPEN),
    )
    op.create_table(
        "alert_reads",
        _fk("alert_reads", "alert_id", "alerts", nullable=False, ondelete="CASCADE"),
        _fk("alert_reads", "user_id", "users", nullable=False, ondelete="CASCADE"),
        _id(),
        _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_reads")),
        sa.UniqueConstraint("alert_id", "user_id", name=op.f("uq_alert_reads_alert_id_user_id")),
    )
    op.create_index(op.f("ix_alert_reads_user_id"), "alert_reads", ["user_id"])
    op.create_table(
        "alert_channels",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("min_severity", sa.String(16), nullable=False),
        sa.Column("events", sa.JSON(), nullable=True),
        sa.Column("config", sa.LargeBinary(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("last_sent_at", UTCDateTime(), nullable=True),
        sa.Column("last_error", sa.String(64), nullable=True),
        sa.Column("last_error_at", UTCDateTime(), nullable=True),
        _id(),
        _created(),
        _check("alert_channels", "kind", "kind", ("telegram", "webhook")),
        _check("alert_channels", "min_severity", "min_severity", SEVERITIES),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_channels")),
        sa.UniqueConstraint("name", name=op.f("uq_alert_channels_name")),
    )
    op.create_table(
        "alert_deliveries",
        _fk("alert_deliveries", "alert_id", "alerts", nullable=False, ondelete="CASCADE"),
        _fk("alert_deliveries", "channel_id", "alert_channels", nullable=False, ondelete="CASCADE"),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", UTCDateTime(), nullable=False),
        sa.Column("last_error", sa.String(64), nullable=True),
        sa.Column("sent_at", UTCDateTime(), nullable=True),
        _id(),
        _created(),
        _check("alert_deliveries", "kind", "kind", ("open", "resolved")),
        _check("alert_deliveries", "status", "status", ("pending", "sent", "failed", "cancelled")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert_deliveries")),
    )
    op.create_index(op.f("ix_alert_deliveries_alert_id"), "alert_deliveries", ["alert_id"])
    op.create_index(op.f("ix_alert_deliveries_channel_id"), "alert_deliveries", ["channel_id"])
    op.create_index(
        "ix_alert_deliveries_status_next_attempt_at",
        "alert_deliveries",
        ["status", "next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_table("alert_deliveries")
    op.drop_table("alert_channels")
    op.drop_table("alert_reads")
    op.drop_table("alerts")
