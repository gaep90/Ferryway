"""Second destination of a stack: ``stack_second_destinations`` and
``backup_copies.origin_copy_id``.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "stack_second_destinations",
        sa.Column("stack_id", sa.Uuid(), nullable=False),
        sa.Column("destination_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("last_success_at", UTCDateTime(), nullable=True),
        sa.Column("last_failure_at", UTCDateTime(), nullable=True),
        sa.Column("last_reason", sa.String(64), nullable=True),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("next_try_at", UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["stack_id"],
            ["stacks.id"],
            name=op.f("fk_stack_second_destinations_stack_id_stacks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["destination_id"],
            ["destinations.id"],
            name=op.f("fk_stack_second_destinations_destination_id_destinations"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("stack_id", name=op.f("pk_stack_second_destinations")),
    )
    op.create_index(
        op.f("ix_stack_second_destinations_destination_id"),
        "stack_second_destinations",
        ["destination_id"],
    )
    # Plain ADD COLUMN: never a rebuild of the table, which other tables reference.
    op.add_column("backup_copies", sa.Column("origin_copy_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_backup_copies_origin_copy_id"), "backup_copies", ["origin_copy_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_backup_copies_origin_copy_id"), "backup_copies")
    op.execute("ALTER TABLE backup_copies DROP COLUMN origin_copy_id")
    op.drop_table("stack_second_destinations")
