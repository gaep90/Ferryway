"""Operations, node inventories, stacks, components, definition versions, Portainer instances
(stage 4); Portainer columns on nodes and enrolment tokens.

The new columns of ``nodes`` and ``enrollment_tokens`` are added without a foreign key: adding
one would rebuild the table on SQLite, and dropping the old table while foreign keys are on
deletes the rows that reference it (certificates, with ``ON DELETE CASCADE``).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-10
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LIVE = "deleted_at IS NULL"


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


SOURCES = ("portainer", "compose_files", "docker")
DRIFTS = ("none", "newer", "moved", "unknown", "not_applicable")


def upgrade() -> None:
    op.add_column("nodes", sa.Column("portainer_match", sa.String(32), nullable=True))
    op.add_column("enrollment_tokens", sa.Column("portainer_instance_id", sa.Uuid(), nullable=True))
    op.add_column(
        "enrollment_tokens", sa.Column("portainer_endpoint_id", sa.Integer(), nullable=True)
    )
    op.create_table(
        "portainer_instances",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("url", sa.String(512), nullable=False),
        sa.Column("api_key", sa.LargeBinary(), nullable=False),
        sa.Column("pinned_cert_pem", sa.Text(), nullable=True),
        sa.Column("ca_pem", sa.Text(), nullable=True),
        sa.Column("allow_http", sa.Boolean(), nullable=False),
        sa.Column("version", sa.String(64), nullable=True),
        sa.Column("last_ok_at", UTCDateTime(), nullable=True),
        sa.Column("last_error", sa.String(512), nullable=True),
        _id(),
        _created(),
        sa.CheckConstraint(
            "pinned_cert_pem IS NULL OR ca_pem IS NULL",
            name=op.f("ck_portainer_instances_one_trust_anchor"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portainer_instances")),
        sa.UniqueConstraint("name", name=op.f("uq_portainer_instances_name")),
    )
    op.create_table(
        "stacks",
        _fk("stacks", "node_id", "nodes", nullable=False, ondelete="CASCADE"),
        sa.Column("key", sa.String(512), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("first_seen_at", UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", UTCDateTime(), nullable=False),
        _fk(
            "stacks",
            "portainer_instance_id",
            "portainer_instances",
            nullable=True,
            ondelete="SET NULL",
        ),
        sa.Column("portainer_stack_id", sa.Integer(), nullable=True),
        sa.Column("definition_source", sa.String(16), nullable=True),
        sa.Column("definition_drift", sa.String(16), nullable=True),
        sa.Column("definition_flags", sa.JSON(), nullable=True),
        sa.Column("definition_read_at", UTCDateTime(), nullable=True),
        sa.Column("definition_signature", sa.String(64), nullable=True),
        sa.Column("definition_attempt_at", UTCDateTime(), nullable=True),
        sa.Column("definition_attempt_signature", sa.String(64), nullable=True),
        sa.Column("definition_failed_reads", sa.Integer(), server_default="0", nullable=False),
        sa.Column("has_database_detected", sa.Boolean(), nullable=False),
        sa.Column("has_database_override", sa.Boolean(), nullable=True),
        sa.Column("max_downtime_minutes", sa.Integer(), nullable=False),
        sa.Column("health_timeout_minutes", sa.Integer(), nullable=False),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
        _id(),
        _created(),
        _check("stacks", "kind", "kind", ("compose", "portainer", "container")),
        _check("stacks", "status", "status", ("present", "missing")),
        _check("stacks", "definition_source", "definition_source", SOURCES),
        _check("stacks", "definition_drift", "definition_drift", DRIFTS),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stacks")),
    )
    op.create_index(op.f("ix_stacks_node_id"), "stacks", ["node_id"])
    op.create_index(
        "uq_stacks_node_key_live",
        "stacks",
        ["node_id", "key"],
        unique=True,
        sqlite_where=sa.text(LIVE),
        postgresql_where=sa.text(LIVE),
    )
    op.create_table(
        "components",
        _fk("components", "stack_id", "stacks", nullable=False, ondelete="CASCADE"),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("key", sa.String(1024), nullable=False),
        sa.Column("docker_id", sa.String(128), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("present", sa.Boolean(), nullable=False),
        sa.Column("first_seen_at", UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", UTCDateTime(), nullable=False),
        sa.Column("included_override", sa.Boolean(), nullable=True),
        sa.Column("locked_reason", sa.String(32), nullable=True),
        _id(),
        _created(),
        _check("components", "kind", "kind", ("container", "volume", "bind", "network", "image")),
        _check(
            "components",
            "locked_reason",
            "locked_reason",
            ("system_path", "network_volume", "ferryway"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_components")),
        sa.UniqueConstraint(
            "stack_id", "kind", "key", name=op.f("uq_components_stack_id_kind_key")
        ),
    )
    op.create_index(op.f("ix_components_stack_id"), "components", ["stack_id"])
    op.create_table(
        "operations",
        sa.Column("type", sa.String(32), nullable=False),
        _fk("operations", "node_id", "nodes", nullable=False, ondelete="CASCADE"),
        _fk("operations", "stack_id", "stacks", nullable=True, ondelete="SET NULL"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("params", sa.JSON(), nullable=True),
        sa.Column("deadline_at", UTCDateTime(), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("detail", sa.String(512), nullable=True),
        _id(),
        _created(),
        _check(
            "operations",
            "status",
            "status",
            (
                "pending",
                "sent",
                "running",
                "succeeded",
                "failed",
                "cancelled",
                "skipped",
                "unknown",
            ),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_operations")),
    )
    op.create_index(op.f("ix_operations_node_id"), "operations", ["node_id"])
    op.create_index(op.f("ix_operations_stack_id"), "operations", ["stack_id"])
    op.create_table(
        "node_inventories",
        _fk("node_inventories", "node_id", "nodes", nullable=False, ondelete="CASCADE"),
        sa.Column("inventory_id", sa.String(64), nullable=False),
        sa.Column("taken_at", UTCDateTime(), nullable=True),
        sa.Column("received_at", UTCDateTime(), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("docker_root_dir", sa.String(1024), nullable=True),
        sa.Column("image_store", sa.String(64), nullable=True),
        sa.Column("api_version", sa.String(16), nullable=True),
        sa.Column("excluded_ferryway_containers", sa.Integer(), nullable=False),
        _id(),
        _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_node_inventories")),
        sa.UniqueConstraint("node_id", name=op.f("uq_node_inventories_node_id")),
    )
    op.create_table(
        "definition_versions",
        _fk("definition_versions", "stack_id", "stacks", nullable=False, ondelete="CASCADE"),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("content_hmac", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("drift", sa.String(16), nullable=True),
        sa.Column("compose_version", sa.String(64), nullable=True),
        sa.Column("operation_id", sa.Uuid(), nullable=True),
        _id(),
        _created(),
        _check("definition_versions", "source", "source", SOURCES),
        _check("definition_versions", "drift", "drift", DRIFTS),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_definition_versions")),
        sa.UniqueConstraint(
            "stack_id", "version", name=op.f("uq_definition_versions_stack_id_version")
        ),
    )
    op.create_index(op.f("ix_definition_versions_stack_id"), "definition_versions", ["stack_id"])


def downgrade() -> None:
    op.drop_table("definition_versions")
    op.drop_table("node_inventories")
    op.drop_table("operations")
    op.drop_table("components")
    op.drop_table("stacks")
    op.drop_table("portainer_instances")
    # Plain ALTER TABLE ... DROP COLUMN (SQLite 3.35 or later, PostgreSQL): a batch rebuild
    # of "nodes" would cascade to the certificates (see the module docstring).
    op.execute("ALTER TABLE enrollment_tokens DROP COLUMN portainer_endpoint_id")
    op.execute("ALTER TABLE enrollment_tokens DROP COLUMN portainer_instance_id")
    op.execute("ALTER TABLE nodes DROP COLUMN portainer_match")
