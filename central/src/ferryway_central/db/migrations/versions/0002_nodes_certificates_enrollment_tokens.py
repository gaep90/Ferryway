"""Nodes, node certificates, enrolment tokens (stage 3).

Partial unique indexes (both SQLite and PostgreSQL support them): a node name is unique among
nodes that are not deleted; a node has at most one active certificate.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LIVE_NODE = "deleted_at IS NULL"
ACTIVE_CERT = "status = 'active'"


def _id() -> sa.Column[Any]:
    return sa.Column("id", sa.Uuid(), nullable=False)


def _created() -> sa.Column[Any]:
    return sa.Column("created_at", UTCDateTime(), nullable=False)


def _node_fk(table: str, column: str, *, nullable: bool, ondelete: str) -> sa.Column[Any]:
    return sa.Column(
        column,
        sa.Uuid(),
        sa.ForeignKey("nodes.id", name=op.f(f"fk_{table}_{column}_nodes"), ondelete=ondelete),
        nullable=nullable,
    )


def upgrade() -> None:
    op.create_table(
        "nodes",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        sa.Column("deleted_at", UTCDateTime(), nullable=True),
        sa.Column("agent_version", sa.String(64), nullable=True),
        sa.Column("protocol_version", sa.Integer(), nullable=True),
        sa.Column("docker_version", sa.String(64), nullable=True),
        sa.Column("docker_api_version", sa.String(16), nullable=True),
        sa.Column("docker_engine_id", sa.String(128), nullable=True),
        sa.Column("architecture", sa.String(16), nullable=True),
        sa.Column("last_seen_at", UTCDateTime(), nullable=True),
        sa.Column("connected", sa.Boolean(), nullable=False),
        sa.Column("clock_skew_ms", sa.BigInteger(), nullable=True),
        sa.Column("docker_reachable", sa.Boolean(), nullable=True),
        sa.Column("docker_error", sa.String(512), nullable=True),
        sa.Column("portainer_instance_id", sa.Uuid(), nullable=True),
        sa.Column("portainer_endpoint_id", sa.Integer(), nullable=True),
        _id(),
        _created(),
        sa.CheckConstraint("status IN ('active', 'revoked')", name=op.f("ck_nodes_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_nodes")),
    )
    op.create_index(
        "uq_nodes_name_live",
        "nodes",
        ["name"],
        unique=True,
        sqlite_where=sa.text(LIVE_NODE),
        postgresql_where=sa.text(LIVE_NODE),
    )
    op.create_table(
        "certificates",
        _node_fk("certificates", "node_id", nullable=False, ondelete="CASCADE"),
        sa.Column("serial", sa.String(64), nullable=False),
        sa.Column("fingerprint_sha256", sa.String(64), nullable=False),
        sa.Column("not_before", UTCDateTime(), nullable=False),
        sa.Column("not_after", UTCDateTime(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("revoked_at", UTCDateTime(), nullable=True),
        _id(),
        _created(),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'superseded', 'revoked')",
            name=op.f("ck_certificates_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_certificates")),
        sa.UniqueConstraint("fingerprint_sha256", name=op.f("uq_certificates_fingerprint_sha256")),
        sa.UniqueConstraint("serial", name=op.f("uq_certificates_serial")),
    )
    op.create_index(op.f("ix_certificates_node_id"), "certificates", ["node_id"])
    op.create_index(
        "uq_certificates_node_active",
        "certificates",
        ["node_id"],
        unique=True,
        sqlite_where=sa.text(ACTIVE_CERT),
        postgresql_where=sa.text(ACTIVE_CERT),
    )
    op.create_table(
        "enrollment_tokens",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column(
            "created_by",
            sa.Uuid(),
            sa.ForeignKey(
                "users.id", name=op.f("fk_enrollment_tokens_created_by_users"), ondelete="SET NULL"
            ),
            nullable=True,
        ),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("used_at", UTCDateTime(), nullable=True),
        _node_fk("enrollment_tokens", "node_id", nullable=True, ondelete="SET NULL"),
        _id(),
        _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_enrollment_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_enrollment_tokens_token_hash")),
    )
    op.create_index(op.f("ix_enrollment_tokens_expires_at"), "enrollment_tokens", ["expires_at"])


def downgrade() -> None:
    op.drop_table("enrollment_tokens")
    op.drop_table("certificates")
    op.drop_table("nodes")
