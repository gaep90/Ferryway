"""At most one open backup per stack: a partial unique index on ``operations``.

Revision ID: s6c3
Revises: s6c2
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "s6c3"
down_revision: str | None = "s6c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPEN_BACKUP = "type = 'backup' AND status IN ('pending', 'sent', 'running', 'unknown')"


def upgrade() -> None:
    op.create_index(
        "uq_operations_open_backup",
        "operations",
        ["stack_id"],
        unique=True,
        sqlite_where=sa.text(_OPEN_BACKUP),
        postgresql_where=sa.text(_OPEN_BACKUP),
    )


def downgrade() -> None:
    op.drop_index("uq_operations_open_backup", table_name="operations")
