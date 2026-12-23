"""Safety option of the backup: ``stacks.full_check``.

Owner decision of 23 Dec: every backup reads the data once with the stack running and again
after a short stop; the second time only the files touched since the last copy, unless this
option of the stack is on. Off for the existing stacks.

Plain ``ADD COLUMN`` / ``DROP COLUMN`` on both databases, never a batch rebuild (see 0012).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "stacks",
        sa.Column("full_check", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("stacks", "full_check")
