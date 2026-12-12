"""Backup rounds (stage 8): schedules, their stacks, runs, lanes and run items. New tables
only; the stage 6 ``operations`` table is not changed (a run item points to its operation).

Revision ID: s8_0001
Revises: 0006
Create Date: 2026-12-11
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "s8_0001"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LIVE = sa.text("deleted_at IS NULL")
_SCHEDULED = sa.text("trigger_kind = 'scheduled'")


def _base(table: str) -> list[Any]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]


def _fk(
    table: str, column: str, target: str, ondelete: str, *, nullable: bool
) -> sa.Column[object]:
    return sa.Column(
        column,
        sa.Uuid(),
        sa.ForeignKey(
            f"{target}.id", name=op.f(f"fk_{table}_{column}_{target}"), ondelete=ondelete
        ),
        nullable=nullable,
    )


def _check(table: str, column: str, values: Sequence[str]) -> sa.CheckConstraint:
    listed = ", ".join(f"'{v}'" for v in values)
    return sa.CheckConstraint(f"{column} IN ({listed})", name=op.f(f"ck_{table}_{column}"))


def _index(table: str, *columns: str) -> None:
    op.create_index(op.f(f"ix_{table}_{'_'.join(columns)}"), table, list(columns))


def upgrade() -> None:
    op.create_table(
        "schedules",
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("name_key", sa.String(300), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("at_time", sa.String(5), nullable=False),
        sa.Column("weekdays", sa.JSON(), nullable=False),
        sa.Column("time_zone", sa.String(64), nullable=False),
        sa.Column("ping_success_url", sa.LargeBinary(), nullable=True),
        sa.Column("ping_failure_url", sa.LargeBinary(), nullable=True),
        sa.Column("ping_success_hint", sa.String(300), nullable=True),
        sa.Column("ping_failure_hint", sa.String(300), nullable=True),
        sa.Column("active_since", UTCDateTime(), nullable=False),
        sa.Column("next_run_at", UTCDateTime(), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
        *_base("schedules"),
    )
    op.create_index(
        "uq_schedules_name_live",
        "schedules",
        ["name_key"],
        unique=True,
        sqlite_where=_LIVE,
        postgresql_where=_LIVE,
    )

    op.create_table(
        "schedule_items",
        _fk("schedule_items", "schedule_id", "schedules", "CASCADE", nullable=False),
        _fk("schedule_items", "stack_id", "stacks", "CASCADE", nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "schedule_id", "stack_id", name=op.f("uq_schedule_items_schedule_id_stack_id")
        ),
        *_base("schedule_items"),
    )
    _index("schedule_items", "schedule_id")
    _index("schedule_items", "stack_id")

    op.create_table(
        "schedule_runs",
        _fk("schedule_runs", "schedule_id", "schedules", "CASCADE", nullable=False),
        sa.Column("trigger_kind", sa.String(16), nullable=False),
        sa.Column("planned_at", UTCDateTime(), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("max_parallel_nodes", sa.Integer(), nullable=False),
        sa.Column("cancel_requested_at", UTCDateTime(), nullable=True),
        sa.Column("interrupted_at", UTCDateTime(), nullable=True),
        sa.Column("count_succeeded", sa.Integer(), nullable=False),
        sa.Column("count_failed", sa.Integer(), nullable=False),
        sa.Column("count_skipped", sa.Integer(), nullable=False),
        sa.Column("count_cancelled", sa.Integer(), nullable=False),
        sa.Column("count_unknown", sa.Integer(), nullable=False),
        sa.Column("ping_kind", sa.String(16), nullable=True),
        sa.Column("ping_status", sa.String(16), nullable=False),
        sa.Column("ping_error", sa.String(64), nullable=True),
        sa.Column("ping_attempts", sa.Integer(), nullable=False),
        sa.Column("ping_at", UTCDateTime(), nullable=True),
        sa.Column("hooks_done_at", UTCDateTime(), nullable=True),
        _check("schedule_runs", "trigger_kind", ("scheduled", "manual")),
        _check(
            "schedule_runs",
            "status",
            ("running", "succeeded", "partial", "failed", "cancelled", "skipped"),
        ),
        _check("schedule_runs", "ping_status", ("none", "pending", "sent", "failed", "expired")),
        *_base("schedule_runs"),
    )
    _index("schedule_runs", "schedule_id")
    op.create_index("ix_schedule_runs_status", "schedule_runs", ["status"])
    op.create_index(
        "uq_schedule_runs_planned",
        "schedule_runs",
        ["schedule_id", "planned_at"],
        unique=True,
        sqlite_where=_SCHEDULED,
        postgresql_where=_SCHEDULED,
    )

    op.create_table(
        "schedule_run_lanes",
        _fk("schedule_run_lanes", "run_id", "schedule_runs", "CASCADE", nullable=False),
        _fk("schedule_run_lanes", "node_id", "nodes", "CASCADE", nullable=False),
        sa.Column("node_name", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        _check("schedule_run_lanes", "state", ("waiting", "active", "done", "skipped")),
        sa.UniqueConstraint("run_id", "node_id", name=op.f("uq_schedule_run_lanes_run_id_node_id")),
        *_base("schedule_run_lanes"),
    )

    op.create_table(
        "schedule_run_items",
        _fk("schedule_run_items", "run_id", "schedule_runs", "CASCADE", nullable=False),
        _fk("schedule_run_items", "lane_id", "schedule_run_lanes", "CASCADE", nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        _fk("schedule_run_items", "stack_id", "stacks", "SET NULL", nullable=True),
        sa.Column("stack_name", sa.String(255), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64), nullable=True),
        _fk("schedule_run_items", "operation_id", "operations", "SET NULL", nullable=True),
        sa.Column("first_operation_id", sa.Uuid(), nullable=True),
        sa.Column("handed_over_at", UTCDateTime(), nullable=True),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("unknown_since", UTCDateTime(), nullable=True),
        sa.Column("duration_s", sa.Integer(), nullable=True),
        sa.Column("downtime_s", sa.Integer(), nullable=True),
        sa.Column("complete", sa.Boolean(), nullable=True),
        sa.Column("late", sa.Boolean(), nullable=False),
        _check(
            "schedule_run_items",
            "state",
            (
                "pending",
                "handing_over",
                "queued",
                "running",
                "succeeded",
                "failed",
                "skipped",
                "cancelled",
                "unknown",
            ),
        ),
        *_base("schedule_run_items"),
    )
    for column in ("run_id", "lane_id", "stack_id", "operation_id"):
        _index("schedule_run_items", column)
    op.create_index("ix_schedule_run_items_state_run", "schedule_run_items", ["state", "run_id"])


def downgrade() -> None:
    op.drop_table("schedule_run_items")
    op.drop_table("schedule_run_lanes")
    op.drop_table("schedule_runs")
    op.drop_table("schedule_items")
    op.drop_table("schedules")
