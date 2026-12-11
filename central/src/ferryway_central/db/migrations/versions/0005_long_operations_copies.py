"""Long operations (stage 6): new nullable columns on ``operations``; operation steps and
logs, resource locks, backup copies.

Only nullable columns without check changes are added to ``operations``, so SQLite never
rebuilds that table (a rebuild with foreign keys on would cascade deletes). The one foreign
key, ``repository_id`` to stage 5's ``repositories``, is written inline in ``ADD COLUMN`` on
SQLite (allowed there for a column whose default is null) and as a named constraint on
PostgreSQL; it has no ``ON DELETE`` (repositories are never deleted, and SQLite does not
reflect the option of an inline key).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPERATION_COLUMNS: tuple[tuple[str, Any], ...] = (
    ("failure_reason", sa.String(64)),
    ("warnings", sa.Integer()),
    ("retry_of", sa.Uuid()),
    ("schedule_id", sa.Uuid()),
    ("copy_kind", sa.String(16)),
    ("sent_at", UTCDateTime()),
    ("unknown_since", UTCDateTime()),
    ("unknown_alerted_at", UTCDateTime()),
    ("cancel_requested_at", UTCDateTime()),
    ("closed_by", sa.String(64)),
    ("result", sa.JSON()),
)


def _fk_operation(table: str) -> sa.Column[object]:
    return sa.Column(
        "operation_id",
        sa.Uuid(),
        sa.ForeignKey(
            "operations.id", name=op.f(f"fk_{table}_operation_id_operations"), ondelete="CASCADE"
        ),
        nullable=False,
    )


def upgrade() -> None:
    for name, type_ in OPERATION_COLUMNS:
        op.add_column("operations", sa.Column(name, type_, nullable=True))
    fk_name = op.f("fk_operations_repository_id_repositories")
    if op.get_bind().dialect.name == "sqlite":
        op.add_column(
            "operations",
            sa.Column(
                "repository_id",
                sa.Uuid(),
                sa.ForeignKey("repositories.id", name=fk_name),
                nullable=True,
            ),
            inline_references=True,
        )
    else:
        op.add_column("operations", sa.Column("repository_id", sa.Uuid(), nullable=True))
        op.create_foreign_key(fk_name, "operations", "repositories", ["repository_id"], ["id"])

    op.create_table(
        "operation_steps",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        _fk_operation("operation_steps"),
        sa.Column("name", sa.String(32), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("message", sa.String(512), nullable=True),
        sa.CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed', 'skipped')",
            name=op.f("ck_operation_steps_state"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_operation_steps")),
        sa.UniqueConstraint(
            "operation_id", "name", name=op.f("uq_operation_steps_operation_id_name")
        ),
    )
    op.create_index(op.f("ix_operation_steps_operation_id"), "operation_steps", ["operation_id"])

    op.create_table(
        "operation_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        _fk_operation("operation_logs"),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("at", UTCDateTime(), nullable=False),
        sa.Column("level", sa.String(8), nullable=False),
        sa.Column("text", sa.String(1024), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_operation_logs")),
        sa.UniqueConstraint("operation_id", "seq", name=op.f("uq_operation_logs_operation_id_seq")),
    )

    op.create_table(
        "resource_locks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("resource_type", sa.String(16), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=False),
        _fk_operation("resource_locks"),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("acquired_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "resource_type IN ('node', 'repository')", name=op.f("ck_resource_locks_resource_type")
        ),
        sa.CheckConstraint("mode IN ('shared', 'exclusive')", name=op.f("ck_resource_locks_mode")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resource_locks")),
        sa.UniqueConstraint(
            "resource_type",
            "resource_id",
            "operation_id",
            name=op.f("uq_resource_locks_resource_type_resource_id_operation_id"),
        ),
    )
    op.create_index(
        "ix_resource_locks_resource", "resource_locks", ["resource_type", "resource_id"]
    )
    op.create_index(op.f("ix_resource_locks_operation_id"), "resource_locks", ["operation_id"])

    op.create_table(
        "backup_copies",
        sa.Column(
            "stack_id",
            sa.Uuid(),
            sa.ForeignKey(
                "stacks.id", name=op.f("fk_backup_copies_stack_id_stacks"), ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column(
            "repository_id",
            sa.Uuid(),
            sa.ForeignKey(
                "repositories.id",
                name=op.f("fk_backup_copies_repository_id_repositories"),
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "operation_id",
            sa.Uuid(),
            sa.ForeignKey(
                "operations.id",
                name=op.f("fk_backup_copies_operation_id_operations"),
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
        sa.Column("node_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("data_snapshot_id", sa.String(64), nullable=False),
        sa.Column("meta_snapshot_id", sa.String(64), nullable=True),
        sa.Column("snapshot_time", UTCDateTime(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("data_added_bytes", sa.BigInteger(), nullable=True),
        sa.Column("file_count", sa.BigInteger(), nullable=True),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("unreadable_count", sa.Integer(), nullable=False),
        sa.Column("definition_version_id", sa.Uuid(), nullable=True),
        sa.Column("downtime_ms", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("meta_attempts", sa.Integer(), nullable=False),
        sa.Column("meta_error", sa.String(512), nullable=True),
        sa.Column("pinned", sa.Boolean(), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('scheduled', 'manual', 'pre_restore', 'migration', 'image')",
            name=op.f("ck_backup_copies_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'meta_pending')", name=op.f("ck_backup_copies_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_backup_copies")),
        sa.UniqueConstraint("operation_id", name=op.f("uq_backup_copies_operation_id")),
    )
    op.create_index(op.f("ix_backup_copies_stack_id"), "backup_copies", ["stack_id"])
    op.create_index(op.f("ix_backup_copies_repository_id"), "backup_copies", ["repository_id"])


def downgrade() -> None:
    op.drop_table("backup_copies")
    op.drop_table("resource_locks")
    op.drop_table("operation_logs")
    op.drop_table("operation_steps")
    with op.batch_alter_table("operations") as batch:
        if op.get_bind().dialect.name != "sqlite":
            batch.drop_constraint(
                op.f("fk_operations_repository_id_repositories"), type_="foreignkey"
            )
        batch.drop_column("repository_id")
        for name, _type in reversed(OPERATION_COLUMNS):
            batch.drop_column(name)
