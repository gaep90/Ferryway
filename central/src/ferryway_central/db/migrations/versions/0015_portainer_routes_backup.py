"""Portainer's Git updates paused by a migration or a restore on another node
(``stack_migrations`` and ``restores``: ``origin_auto_update``, ``updates_state``); backup of
Portainer's configuration (``portainer_backup_settings``, ``portainer_backups``).

Existing tables only get nullable columns without keys or constraints, with plain ``ADD COLUMN``
/ ``DROP COLUMN``: SQLite never rebuilds them (see ``stack_migrations``).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_HOLDERS = ("stack_migrations", "restores")


def upgrade() -> None:
    for table in _HOLDERS:
        op.add_column(table, sa.Column("origin_auto_update", sa.LargeBinary(), nullable=True))
        op.add_column(table, sa.Column("updates_state", sa.String(16), nullable=True))
    op.create_table(
        "portainer_backup_settings",
        sa.Column("instance_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("at", sa.String(5), nullable=False),
        sa.Column("weekdays", sa.JSON(), nullable=False),
        sa.Column("keep", sa.JSON(), nullable=False),
        sa.Column("next_run_at", UTCDateTime(), nullable=True),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["instance_id"],
            ["portainer_instances.id"],
            name=op.f("fk_portainer_backup_settings_instance_id_portainer_instances"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("instance_id", name=op.f("pk_portainer_backup_settings")),
    )
    op.create_table(
        "portainer_backups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("instance_id", sa.Uuid(), nullable=False),
        sa.Column("instance_name", sa.String(64), nullable=False),
        sa.Column("portainer_version", sa.String(64), nullable=True),
        sa.Column("destination_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_id", sa.String(64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("forgotten_at", UTCDateTime(), nullable=True),
        sa.CheckConstraint(
            "trigger IN ('schedule', 'late', 'manual')",
            name=op.f("ck_portainer_backups_trigger"),
        ),
        sa.CheckConstraint(
            "status IN ('ok', 'unchecked', 'failed', 'forgotten')",
            name=op.f("ck_portainer_backups_status"),
        ),
        sa.ForeignKeyConstraint(
            ["destination_id"],
            ["destinations.id"],
            name=op.f("fk_portainer_backups_destination_id_destinations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portainer_backups")),
    )
    op.create_index(op.f("ix_portainer_backups_instance_id"), "portainer_backups", ["instance_id"])
    op.create_index(
        op.f("ix_portainer_backups_destination_id"), "portainer_backups", ["destination_id"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_portainer_backups_destination_id"), table_name="portainer_backups")
    op.drop_index(op.f("ix_portainer_backups_instance_id"), table_name="portainer_backups")
    op.drop_table("portainer_backups")
    op.drop_table("portainer_backup_settings")
    for table in reversed(_HOLDERS):
        op.drop_column(table, "updates_state")
        op.drop_column(table, "origin_auto_update")
