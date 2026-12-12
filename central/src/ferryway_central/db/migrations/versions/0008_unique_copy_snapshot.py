"""One copy per data snapshot in a repository: a unique index on ``backup_copies``.

Stage 6 checks this in the application under the repository lock (a result that reports a
snapshot id already used by another copy records no copy, warning ``snapshot_reused``); the
index makes the database refuse it as well. Deferred until the alerts revision (0007) joined
the chain.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAME = "uq_backup_copies_repository_snapshot"


def upgrade() -> None:
    # A database written before the application check could hold two copies of one snapshot.
    # Refuse with a clear message instead of a bare integrity error; nothing is changed.
    duplicate = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT COUNT(*) FROM (SELECT repository_id, data_snapshot_id FROM backup_copies "
                "GROUP BY repository_id, data_snapshot_id HAVING COUNT(*) > 1) AS d"
            )
        )
        .scalar()
    )
    if duplicate:
        raise RuntimeError(
            f"{duplicate} data snapshots are recorded by more than one copy in the same "
            "repository; remove the extra copy rows, then start the central again"
        )
    op.create_index(_NAME, "backup_copies", ["repository_id", "data_snapshot_id"], unique=True)


def downgrade() -> None:
    op.drop_index(_NAME, table_name="backup_copies")
