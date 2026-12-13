"""Definition-only copies: ``backup_copies.definition_only``.

Owner decision of 11 Dec: a stack with nothing to copy (no volume or bind folder, or all
excluded) still gets a copy holding its definition only. Existing copies all hold data.

Revision ID: dec_decA_0001
Revises: 0011
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "dec_decA_0001"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("backup_copies") as batch:
        batch.add_column(
            sa.Column("definition_only", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    with op.batch_alter_table("backup_copies") as batch:
        batch.drop_column("definition_only")
