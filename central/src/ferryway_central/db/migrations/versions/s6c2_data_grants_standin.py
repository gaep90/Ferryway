"""STAGE 5 STAND-IN: the data grant table as the stage 5 design describes it.

Integrator: drop this revision when stage 5 (which creates ``data_grants`` itself) is merged,
and make the next revision follow ``s6c1``.

Revision ID: s6c2
Revises: s6c1
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "s6c2"
down_revision: str | None = "s6c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "data_grants",
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("repository_id", sa.Uuid(), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("expires_at", UTCDateTime(), nullable=False),
        sa.Column("ended_at", UTCDateTime(), nullable=True),
        sa.Column("end_reason", sa.String(16), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint("mode IN ('write', 'read')", name=op.f("ck_data_grants_mode")),
        sa.CheckConstraint(
            "end_reason IN ('finished', 'cancelled', 'revoked', 'expired')",
            name=op.f("ck_data_grants_end_reason"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_data_grants")),
    )
    for column in ("operation_id", "node_id", "repository_id"):
        op.create_index(op.f(f"ix_data_grants_{column}"), "data_grants", [column])


def downgrade() -> None:
    op.drop_table("data_grants")
