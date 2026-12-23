"""What a user chose for the Overview: ``users.overview_prefs``.

Owner decision of 23 Dec: the Overview has three views and each user customises them in their
own settings. Null: the initial values.

Plain ``ADD COLUMN`` / ``DROP COLUMN`` on both databases, never a batch rebuild (see 0012).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("overview_prefs", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "overview_prefs")
