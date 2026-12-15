"""Definition-only copies: ``backup_copies.definition_only``.

Owner decision of 11 Dec: a stack with nothing to copy (no volume or bind folder, or all
excluded) still gets a copy holding its definition only. Existing copies all hold data.

Plain ``ADD COLUMN`` / ``DROP COLUMN`` on both databases, never a batch rebuild: on SQLite a
rebuild drops ``backup_copies`` while foreign keys are on, and that runs ``ON DELETE SET NULL``
on ``restores.copy_id`` (see revision 0010). SQLite 3.35 or later drops the column in place.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "backup_copies",
        sa.Column("definition_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("backup_copies", "definition_only")
