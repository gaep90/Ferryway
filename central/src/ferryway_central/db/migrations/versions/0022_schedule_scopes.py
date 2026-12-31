"""Schedules of a whole node and with a destination of their own: ``schedule_scopes`` and
``schedule_exclusions``. Definitions read through Portainer stop saying "moved": the compose
file was looked for on the node, where Portainer does not keep it. Nodes outside the network:
the address they use and what they may send. Destinations of kind ``nfs`` (the CHECK is edited in
place on SQLite, as in revision 0018).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-30
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


OLD_KINDS = "kind IN ('local', 'smb', 'sftp', 'ftp', 's3')"
NEW_KINDS = "kind IN ('local', 'nfs', 'smb', 'sftp', 'ftp', 's3')"


def _sqlite_edit_table(table: str, pattern: str, replacement: str) -> None:
    """Replace ``pattern`` (a regular expression that must match exactly once) in the stored
    ``CREATE TABLE`` text of ``table`` (SQLite's documented procedure, see the module doc)."""
    conn = op.get_bind()
    sql = conn.exec_driver_sql(
        "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?", (table,)
    ).scalar_one()
    new_sql, count = re.subn(pattern, replacement, sql)
    if count != 1:
        raise RuntimeError(f"unexpected schema of table {table}: cannot edit it in place")
    version = conn.exec_driver_sql("PRAGMA schema_version").scalar_one()
    conn.exec_driver_sql("PRAGMA writable_schema = ON")
    try:
        conn.exec_driver_sql(
            "UPDATE sqlite_schema SET sql = ? WHERE type = 'table' AND name = ?",
            (new_sql, table),
        )
        conn.exec_driver_sql(f"PRAGMA schema_version = {int(version) + 1}")
    finally:
        conn.exec_driver_sql("PRAGMA writable_schema = OFF")
    check = conn.exec_driver_sql("PRAGMA integrity_check").scalar_one()
    if check != "ok":
        raise RuntimeError(f"integrity check failed after editing table {table}")


def _replace_kinds(old: str, new: str) -> None:
    if op.get_bind().dialect.name == "sqlite":
        _sqlite_edit_table("destinations", re.escape(f"CHECK ({old})"), f"CHECK ({new})")
    else:
        op.drop_constraint(op.f("ck_destinations_kind"), "destinations", type_="check")
        op.create_check_constraint(op.f("ck_destinations_kind"), "destinations", new)


def upgrade() -> None:
    _replace_kinds(OLD_KINDS, NEW_KINDS)
    op.add_column("nodes", sa.Column("remote", sa.Boolean(), nullable=True))
    op.add_column("nodes", sa.Column("upload_limit_mbit", sa.Integer(), nullable=True))
    op.add_column("enrollment_tokens", sa.Column("remote", sa.Boolean(), nullable=True))
    op.create_table(
        "schedule_scopes",
        sa.Column("schedule_id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=True),
        sa.Column("destination_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["schedule_id"],
            ["schedules.id"],
            name=op.f("fk_schedule_scopes_schedule_id_schedules"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["node_id"],
            ["nodes.id"],
            name=op.f("fk_schedule_scopes_node_id_nodes"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["destination_id"],
            ["destinations.id"],
            name=op.f("fk_schedule_scopes_destination_id_destinations"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("schedule_id", name=op.f("pk_schedule_scopes")),
    )
    op.create_index(op.f("ix_schedule_scopes_node_id"), "schedule_scopes", ["node_id"])
    op.create_index(
        op.f("ix_schedule_scopes_destination_id"), "schedule_scopes", ["destination_id"]
    )
    op.create_table(
        "schedule_exclusions",
        sa.Column("schedule_id", sa.Uuid(), nullable=False),
        sa.Column("stack_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.ForeignKeyConstraint(
            ["schedule_id"],
            ["schedules.id"],
            name=op.f("fk_schedule_exclusions_schedule_id_schedules"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["stack_id"],
            ["stacks.id"],
            name=op.f("fk_schedule_exclusions_stack_id_stacks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("schedule_id", "stack_id", name=op.f("pk_schedule_exclusions")),
    )
    op.create_index(op.f("ix_schedule_exclusions_stack_id"), "schedule_exclusions", ["stack_id"])
    op.execute(
        "UPDATE definition_versions SET drift = 'not_applicable' "
        "WHERE source = 'portainer' AND drift = 'moved'"
    )
    op.execute(
        "UPDATE stacks SET definition_drift = 'not_applicable' WHERE definition_drift = 'moved' "
        "AND id IN (SELECT stack_id FROM definition_versions v WHERE v.source = 'portainer' "
        "AND v.version = (SELECT MAX(w.version) FROM definition_versions w "
        "WHERE w.stack_id = v.stack_id))"
    )


def downgrade() -> None:
    # Refused while an NFS destination exists: its repositories cannot be left without one.
    if op.get_bind().scalar(sa.text("SELECT COUNT(*) FROM destinations WHERE kind = 'nfs'")):
        raise RuntimeError("delete the NFS destinations first")
    _replace_kinds(NEW_KINDS, OLD_KINDS)
    op.drop_table("schedule_exclusions")
    op.drop_table("schedule_scopes")
    op.drop_column("enrollment_tokens", "remote")
    op.drop_column("nodes", "upload_limit_mbit")
    op.drop_column("nodes", "remote")
