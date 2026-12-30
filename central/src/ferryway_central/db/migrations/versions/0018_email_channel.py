"""Email channels: ``alert_channels.kind`` also takes ``email``.

On SQLite the CHECK is edited in place, as in revision 0010: rebuilding the table would delete
the deliveries that reference it.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-29
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "kind IN ('telegram', 'webhook')"
NEW = "kind IN ('telegram', 'webhook', 'email')"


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


def _replace(old: str, new: str) -> None:
    if op.get_bind().dialect.name == "sqlite":
        _sqlite_edit_table("alert_channels", re.escape(f"CHECK ({old})"), f"CHECK ({new})")
    else:
        op.drop_constraint(op.f("ck_alert_channels_kind"), "alert_channels", type_="check")
        op.create_check_constraint(op.f("ck_alert_channels_kind"), "alert_channels", new)


def upgrade() -> None:
    _replace(OLD, NEW)


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM alert_channels WHERE kind = 'email'"))
    _replace(NEW, OLD)
