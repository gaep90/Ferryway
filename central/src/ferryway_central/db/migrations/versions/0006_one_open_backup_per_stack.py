"""At most one open backup per stack: a partial unique index on ``operations``.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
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
