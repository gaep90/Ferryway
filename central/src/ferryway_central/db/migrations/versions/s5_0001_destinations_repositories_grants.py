"""Destinations, the stack's destination, repositories, data grants (stage 5).

New tables only: no existing table is altered (a foreign key added to ``stacks`` would rebuild
it on SQLite, see 0003).

Revision ID: s5_0001
Revises: 0003
Create Date: 2026-12-10
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "s5_0001"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column[Any]:
    return sa.Column("id", sa.Uuid(), nullable=False)


def _created() -> sa.Column[Any]:
    return sa.Column("created_at", UTCDateTime(), nullable=False)


def _fk(
    table: str, column: str, target: str, *, ondelete: str, primary_key: bool = False
) -> sa.Column[Any]:
    return sa.Column(
        column,
        sa.Uuid(),
        sa.ForeignKey(
            f"{target}.id", name=op.f(f"fk_{table}_{column}_{target}"), ondelete=ondelete
        ),
        nullable=False,
        primary_key=primary_key,
    )


def _check(table: str, name: str, column: str, values: tuple[str, ...]) -> sa.CheckConstraint:
    listed = ", ".join(f"'{v}'" for v in values)
    return sa.CheckConstraint(f"{column} IN ({listed})", name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    op.create_table(
        "destinations",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("secrets", sa.LargeBinary(), nullable=True),
        sa.Column("root", sa.String(255), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("status_since", UTCDateTime(), nullable=True),
        sa.Column("last_error", sa.String(512), nullable=True),
        sa.Column("last_test_at", UTCDateTime(), nullable=True),
        sa.Column("last_test_result", sa.JSON(), nullable=True),
        sa.Column("space_total", sa.BigInteger(), nullable=True),
        sa.Column("space_used", sa.BigInteger(), nullable=True),
        sa.Column("space_free", sa.BigInteger(), nullable=True),
        sa.Column("space_at", UTCDateTime(), nullable=True),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        _id(),
        _created(),
        _check("destinations", "kind", "kind", ("local", "smb", "sftp", "ftp", "s3")),
        _check("destinations", "role", "role", ("primary", "secondary")),
        _check("destinations", "status", "status", ("ok", "failing", "disabled")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_destinations")),
        sa.UniqueConstraint("name", name=op.f("uq_destinations_name")),
    )
    op.create_table(
        "stack_destinations",
        _fk("stack_destinations", "stack_id", "stacks", ondelete="CASCADE", primary_key=True),
        _fk("stack_destinations", "destination_id", "destinations", ondelete="RESTRICT"),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("stack_id", name=op.f("pk_stack_destinations")),
    )
    op.create_index(
        op.f("ix_stack_destinations_destination_id"), "stack_destinations", ["destination_id"]
    )
    op.create_table(
        "repositories",
        _fk("repositories", "stack_id", "stacks", ondelete="RESTRICT"),
        _fk("repositories", "destination_id", "destinations", ondelete="RESTRICT"),
        sa.Column("path", sa.String(255), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("restic_id", sa.String(64), nullable=True),
        sa.Column("chunker_polynomial", sa.String(32), nullable=True),
        sa.Column("repo_version", sa.Integer(), nullable=True),
        sa.Column("last_check_at", UTCDateTime(), nullable=True),
        sa.Column("last_check_result", sa.JSON(), nullable=True),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        _id(),
        _created(),
        _check(
            "repositories",
            "status",
            "status",
            ("ready", "missing", "password_mismatch", "unreachable", "check_failed"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repositories")),
        sa.UniqueConstraint(
            "stack_id", "destination_id", name=op.f("uq_repositories_stack_id_destination_id")
        ),
    )
    op.create_index(op.f("ix_repositories_stack_id"), "repositories", ["stack_id"])
    op.create_index(op.f("ix_repositories_destination_id"), "repositories", ["destination_id"])
    op.create_table(
        "data_grants",
        _fk("data_grants", "operation_id", "operations", ondelete="CASCADE"),
        _fk("data_grants", "node_id", "nodes", ondelete="CASCADE"),
        _fk("data_grants", "repository_id", "repositories", ondelete="CASCADE"),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("ended_at", UTCDateTime(), nullable=True),
        sa.Column("end_reason", sa.String(16), nullable=True),
        _id(),
        _created(),
        _check("data_grants", "mode", "mode", ("write", "read")),
        _check(
            "data_grants",
            "end_reason",
            "end_reason",
            ("finished", "cancelled", "revoked", "expired"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_data_grants")),
    )
    op.create_index(op.f("ix_data_grants_operation_id"), "data_grants", ["operation_id"])
    op.create_index(op.f("ix_data_grants_node_id"), "data_grants", ["node_id"])
    op.create_index(op.f("ix_data_grants_repository_id"), "data_grants", ["repository_id"])


def downgrade() -> None:
    op.drop_table("data_grants")
    op.drop_table("repositories")
    op.drop_table("stack_destinations")
    op.drop_table("destinations")
