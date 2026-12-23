"""Migration of a stack to another node (phase 2, central side): ``stack_migrations``; the
back-references ``operations.migration_id``, ``backup_copies.migration_id``, ``hot`` and
``image_refs``, ``stack_key_claims.migration_id``; ``nodes.agent_operation_types``; at most
one open migration per stack.

Only nullable columns (or ``hot`` with a server default) without foreign keys or check
constraints are added to existing tables, with plain ``ADD COLUMN`` / ``DROP COLUMN``: SQLite
never rebuilds them (see revisions 0010 and 0012). The new table's own foreign keys point to
``stacks``, ``nodes`` and itself only.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPEN = "state NOT IN ('closed', 'returned', 'cancelled', 'failed')"
_STATES = (
    "checking",
    "ready",
    "precopying",
    "precopied",
    "switch_checking",
    "switching",
    "rolling_back",
    "rolled_back",
    "rollback_failed",
    "pending_confirmation",
    "returning",
    "cleaning",
    "closed",
    "returned",
    "cancelled",
    "failed",
)


def upgrade() -> None:
    op.add_column("nodes", sa.Column("agent_operation_types", sa.JSON(), nullable=True))
    op.add_column("operations", sa.Column("migration_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_operations_migration_id"), "operations", ["migration_id"])
    op.add_column("backup_copies", sa.Column("migration_id", sa.Uuid(), nullable=True))
    op.add_column(
        "backup_copies",
        sa.Column("hot", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("backup_copies", sa.Column("image_refs", sa.JSON(), nullable=True))
    op.add_column("stack_key_claims", sa.Column("migration_id", sa.Uuid(), nullable=True))

    op.create_table(
        "stack_migrations",
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("stack_id", sa.Uuid(), nullable=False),
        sa.Column("origin_node_id", sa.Uuid(), nullable=False),
        sa.Column("target_node_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=True),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.Column("choices", sa.JSON(), nullable=False),
        sa.Column("recreate_route", sa.String(32), nullable=True),
        sa.Column("route_reason", sa.String(64), nullable=True),
        sa.Column("expected_key", sa.String(512), nullable=True),
        sa.Column("preflight", sa.JSON(), nullable=True),
        sa.Column("network_specs", sa.LargeBinary(), nullable=True),
        sa.Column("preflight_at", UTCDateTime(), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("retry_of", sa.Uuid(), nullable=True),
        sa.Column("source_copy_id", sa.Uuid(), nullable=True),
        sa.Column("hot_copy_id", sa.Uuid(), nullable=True),
        sa.Column("final_copy_id", sa.Uuid(), nullable=True),
        sa.Column("image_copy_ids", sa.JSON(), nullable=True),
        sa.Column("precopy_operation_id", sa.Uuid(), nullable=True),
        sa.Column("switch_operation_id", sa.Uuid(), nullable=True),
        sa.Column("return_operation_id", sa.Uuid(), nullable=True),
        sa.Column("cleanup_operation_id", sa.Uuid(), nullable=True),
        sa.Column("stop_operation_id", sa.Uuid(), nullable=True),
        sa.Column("arrival_stop_id", sa.Uuid(), nullable=True),
        sa.Column("step", sa.String(32), nullable=True),
        sa.Column("phase", sa.String(32), nullable=True),
        sa.Column("phase_until", UTCDateTime(), nullable=True),
        sa.Column("origin_action", sa.String(16), nullable=True),
        sa.Column("origin_was_running", sa.Boolean(), nullable=True),
        sa.Column("previous_policies", sa.JSON(), nullable=True),
        sa.Column("stopped_containers", sa.JSON(), nullable=True),
        sa.Column("origin_portainer_stack_id", sa.Integer(), nullable=True),
        sa.Column("origin_portainer_instance_id", sa.Uuid(), nullable=True),
        sa.Column("portainer_stack_id_created", sa.Integer(), nullable=True),
        sa.Column("portainer_create_sent_at", UTCDateTime(), nullable=True),
        sa.Column("recreated_key", sa.String(512), nullable=True),
        sa.Column("first_stop_at", UTCDateTime(), nullable=True),
        sa.Column("switched_at", UTCDateTime(), nullable=True),
        sa.Column("downtime_ms", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", UTCDateTime(), nullable=True),
        sa.Column("confirmed_by", sa.String(64), nullable=True),
        sa.Column("closed_at", UTCDateTime(), nullable=True),
        sa.Column("failure_step", sa.String(32), nullable=True),
        sa.Column("failure_reason", sa.String(64), nullable=True),
        sa.Column("arrival_objects", sa.JSON(), nullable=True),
        sa.Column("removed", sa.JSON(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "state IN (" + ", ".join(f"'{s}'" for s in _STATES) + ")",
            name=op.f("ck_stack_migrations_state"),
        ),
        sa.ForeignKeyConstraint(
            ["stack_id"],
            ["stacks.id"],
            name=op.f("fk_stack_migrations_stack_id_stacks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["origin_node_id"],
            ["nodes.id"],
            name=op.f("fk_stack_migrations_origin_node_id_nodes"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_node_id"],
            ["nodes.id"],
            name=op.f("fk_stack_migrations_target_node_id_nodes"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["retry_of"],
            ["stack_migrations.id"],
            name=op.f("fk_stack_migrations_retry_of_stack_migrations"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stack_migrations")),
    )
    op.create_index(op.f("ix_stack_migrations_stack_id"), "stack_migrations", ["stack_id"])
    op.create_index(op.f("ix_stack_migrations_state"), "stack_migrations", ["state"])
    op.create_index(
        "uq_stack_migrations_open",
        "stack_migrations",
        ["stack_id"],
        unique=True,
        sqlite_where=sa.text(_OPEN),
        postgresql_where=sa.text(_OPEN),
    )
    _drop_network_settings()


def _drop_network_settings() -> None:
    """Results of ``migration.source.check`` written by a development build of this revision hold
    the networks' labels and options in clear (``spec_b64``); they outlive a downgrade, which
    drops the table of the migrations and not their operations."""
    operations = sa.table(
        "operations",
        sa.column("id", sa.Uuid()),
        sa.column("type", sa.String()),
        sa.column("result", sa.JSON()),
    )
    conn = op.get_bind()
    rows = conn.execute(
        sa.select(operations.c.id, operations.c.result).where(
            operations.c.type == "migration.source.check"
        )
    ).all()
    for op_id, result in rows:
        networks = (result or {}).get("networks")
        if not networks:
            continue
        clean = [{k: v for k, v in n.items() if k != "spec_b64"} for n in networks]
        conn.execute(
            operations.update()
            .where(operations.c.id == op_id)
            .values(result={**result, "networks": clean})
        )


def downgrade() -> None:
    op.drop_index("uq_stack_migrations_open", table_name="stack_migrations")
    op.drop_index(op.f("ix_stack_migrations_state"), table_name="stack_migrations")
    op.drop_index(op.f("ix_stack_migrations_stack_id"), table_name="stack_migrations")
    op.drop_table("stack_migrations")
    op.drop_column("stack_key_claims", "migration_id")
    op.drop_column("backup_copies", "image_refs")
    op.drop_column("backup_copies", "hot")
    op.drop_column("backup_copies", "migration_id")
    op.drop_index(op.f("ix_operations_migration_id"), table_name="operations")
    op.drop_column("operations", "migration_id")
    op.drop_column("nodes", "agent_operation_types")
