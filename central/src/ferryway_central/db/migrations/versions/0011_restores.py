"""Restore (stage 10, central side): restore plans and runs, stack key claims, the node
history of a stack; ``operations.parent_id`` and ``restore_id``, ``backup_copies.restore_id``;
at most one open restore per stack.

Only nullable columns without foreign keys are added to existing tables, so SQLite never
rebuilds them.

``operations.parent_id`` and its index ``ix_operations_parent_id`` are shared with stage 9
(revision 0010, which adds them and drops them on its own downgrade once ``restore_id`` is
gone). This revision adds them only when absent and never drops them: after its downgrade the
schema is exactly revision 0010's.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPEN_RESTORE = "type = 'restore' AND status IN ('pending', 'sent', 'running', 'unknown')"


def _has_column(table: str, column: str) -> bool:
    return any(c["name"] == column for c in sa.inspect(op.get_bind()).get_columns(table))


def _has_index(table: str, name: str) -> bool:
    return any(i["name"] == name for i in sa.inspect(op.get_bind()).get_indexes(table))


def upgrade() -> None:
    if not _has_column("operations", "parent_id"):
        op.add_column("operations", sa.Column("parent_id", sa.Uuid(), nullable=True))
    if not _has_index("operations", op.f("ix_operations_parent_id")):
        op.create_index(op.f("ix_operations_parent_id"), "operations", ["parent_id"])
    op.add_column("operations", sa.Column("restore_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_operations_restore_id"), "operations", ["restore_id"])
    op.create_index(
        "uq_operations_open_restore",
        "operations",
        ["stack_id"],
        unique=True,
        sqlite_where=sa.text(_OPEN_RESTORE),
        postgresql_where=sa.text(_OPEN_RESTORE),
    )
    op.add_column("backup_copies", sa.Column("restore_id", sa.Uuid(), nullable=True))

    op.create_table(
        "restores",
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("stack_id", sa.Uuid(), nullable=False),
        sa.Column("copy_id", sa.Uuid(), nullable=True),
        sa.Column("repository_id", sa.Uuid(), nullable=True),
        sa.Column("data_snapshot_id", sa.String(64), nullable=False),
        sa.Column("meta_snapshot_id", sa.String(64), nullable=True),
        sa.Column("source_node_id", sa.Uuid(), nullable=True),
        sa.Column("target_node_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.Column("recreate_route", sa.String(32), nullable=True),
        sa.Column("route_reason", sa.String(64), nullable=True),
        sa.Column("expected_key", sa.String(512), nullable=True),
        sa.Column("confirm_overwrite_files", sa.Boolean(), nullable=False),
        sa.Column("skip_safety_copy", sa.Boolean(), nullable=False),
        sa.Column("accepted_warnings", sa.JSON(), nullable=False),
        sa.Column("preflight", sa.JSON(), nullable=True),
        sa.Column("preflight_at", UTCDateTime(), nullable=True),
        sa.Column("step", sa.String(32), nullable=True),
        sa.Column("phase", sa.String(32), nullable=True),
        sa.Column("phase_until", UTCDateTime(), nullable=True),
        sa.Column("safety_copy_id", sa.Uuid(), nullable=True),
        sa.Column("stop_operation_id", sa.Uuid(), nullable=True),
        sa.Column("arrival_stop_id", sa.Uuid(), nullable=True),
        sa.Column("origin_action", sa.String(16), nullable=True),
        sa.Column("previous_policies", sa.JSON(), nullable=True),
        sa.Column("stopped_containers", sa.JSON(), nullable=True),
        sa.Column("data_written", sa.Boolean(), nullable=False),
        sa.Column("portainer_stack_id_created", sa.Integer(), nullable=True),
        sa.Column("portainer_instance_id", sa.Uuid(), nullable=True),
        sa.Column("recreated_key", sa.String(512), nullable=True),
        sa.Column("switched_at", UTCDateTime(), nullable=True),
        sa.Column("first_stop_at", UTCDateTime(), nullable=True),
        sa.Column("downtime_ms", sa.BigInteger(), nullable=True),
        sa.Column("failure_reason", sa.String(64), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "state IN ('draft', 'checking', 'ready', 'started', 'discarded')",
            name=op.f("ck_restores_state"),
        ),
        sa.CheckConstraint(
            "mode IN ('in_place', 'new_volumes', 'full_stack')", name=op.f("ck_restores_mode")
        ),
        sa.ForeignKeyConstraint(
            ["stack_id"],
            ["stacks.id"],
            name=op.f("fk_restores_stack_id_stacks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["copy_id"],
            ["backup_copies.id"],
            name=op.f("fk_restores_copy_id_backup_copies"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["target_node_id"],
            ["nodes.id"],
            name=op.f("fk_restores_target_node_id_nodes"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["operation_id"],
            ["operations.id"],
            name=op.f("fk_restores_operation_id_operations"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_restores")),
    )
    op.create_index(op.f("ix_restores_stack_id"), "restores", ["stack_id"])
    op.create_index(op.f("ix_restores_copy_id"), "restores", ["copy_id"])
    op.create_index(op.f("ix_restores_operation_id"), "restores", ["operation_id"])

    op.create_table(
        "stack_key_claims",
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(512), nullable=False),
        sa.Column("stack_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("restore_id", sa.Uuid(), nullable=True),
        sa.Column("origin_unreachable", sa.Boolean(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=True),
        sa.Column("stopped_at", UTCDateTime(), nullable=True),
        sa.Column("closed_at", UTCDateTime(), nullable=True),
        sa.Column("closed_reason", sa.String(16), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('reserved', 'remnant')", name=op.f("ck_stack_key_claims_kind")
        ),
        sa.ForeignKeyConstraint(
            ["node_id"],
            ["nodes.id"],
            name=op.f("fk_stack_key_claims_node_id_nodes"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["stack_id"],
            ["stacks.id"],
            name=op.f("fk_stack_key_claims_stack_id_stacks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stack_key_claims")),
    )
    op.create_index(op.f("ix_stack_key_claims_node_id"), "stack_key_claims", ["node_id"])
    op.create_index(op.f("ix_stack_key_claims_stack_id"), "stack_key_claims", ["stack_id"])
    op.create_index(
        "uq_stack_key_claims_open",
        "stack_key_claims",
        ["node_id", "key"],
        unique=True,
        sqlite_where=sa.text("closed_at IS NULL"),
        postgresql_where=sa.text("closed_at IS NULL"),
    )

    op.create_table(
        "stack_node_history",
        sa.Column("stack_id", sa.Uuid(), nullable=False),
        sa.Column("from_node_id", sa.Uuid(), nullable=True),
        sa.Column("to_node_id", sa.Uuid(), nullable=False),
        sa.Column("at", UTCDateTime(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["stack_id"],
            ["stacks.id"],
            name=op.f("fk_stack_node_history_stack_id_stacks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stack_node_history")),
    )
    op.create_index(op.f("ix_stack_node_history_stack_id"), "stack_node_history", ["stack_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_stack_node_history_stack_id"), table_name="stack_node_history")
    op.drop_table("stack_node_history")
    op.drop_index("uq_stack_key_claims_open", table_name="stack_key_claims")
    op.drop_index(op.f("ix_stack_key_claims_stack_id"), table_name="stack_key_claims")
    op.drop_index(op.f("ix_stack_key_claims_node_id"), table_name="stack_key_claims")
    op.drop_table("stack_key_claims")
    op.drop_index(op.f("ix_restores_operation_id"), table_name="restores")
    op.drop_index(op.f("ix_restores_copy_id"), table_name="restores")
    op.drop_index(op.f("ix_restores_stack_id"), table_name="restores")
    op.drop_table("restores")
    op.drop_column("backup_copies", "restore_id")
    op.drop_index("uq_operations_open_restore", table_name="operations")
    op.drop_index(op.f("ix_operations_restore_id"), table_name="operations")
    op.drop_column("operations", "restore_id")
    # parent_id and ix_operations_parent_id belong to revision 0010 (module docstring).
