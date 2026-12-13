"""Retention and maintenance (stage 9): retention policies, repository check state, unknown
snapshots, maintenance passes; stage 9 columns of ``backup_copies`` and ``operations``.

Two existing constraints change, and on SQLite neither change rebuilds a table:

- ``operations.node_id`` becomes nullable (the central's own maintenance operations have no
  node). A batch rebuild of ``operations`` would drop the old table while foreign keys are on,
  and that cascades: steps, logs, locks and grants of every operation would be deleted (see
  revision 0005), and copies would lose their operation link.
- ``ck_backup_copies_status`` gains the states ``forget_pending``, ``forgotten`` and
  ``missing``. ``backup_copies`` may be referenced by later tables (stage 10 restores), so it is
  not rebuilt either.

Both are changes that leave the stored rows valid as they are (a NOT NULL removed, a CHECK
widened). SQLite documents a procedure for exactly these, editing the table's SQL text in
``sqlite_schema`` and bumping ``schema_version`` inside the transaction
(https://www.sqlite.org/lang_altertable.html#otheralter, "removing CHECK or FOREIGN KEY or NOT
NULL constraints"); ``PRAGMA integrity_check`` must pass afterwards. PostgreSQL uses plain
``ALTER TABLE``.

``operations.parent_id`` (a nullable uuid with the index ``ix_operations_parent_id``) is
also needed by stage 10: it is added here only when absent, and the downgrade keeps it when
stage 10's ``restore_id`` column is there too (stage 10 then owns it). Stage 10's revision,
which follows this one, must likewise add the column and the index only when absent and drop
them only when present.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-11
"""

import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from ferryway_central.db.types import UTCDateTime

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUS_OLD = "status IN ('ok', 'meta_pending')"
STATUS_NEW = "status IN ('ok', 'meta_pending', 'forget_pending', 'forgotten', 'missing')"
LIVE = "status IN ('ok', 'meta_pending')"

COPY_COLUMNS: tuple[tuple[str, Any], ...] = (
    ("retention_time", UTCDateTime()),
    ("pinned_at", UTCDateTime()),
    ("pinned_by", sa.String(64)),
    ("pin_note", sa.String(200)),
    ("retention_reasons", sa.JSON()),
    ("retention_at", UTCDateTime()),
    ("forget_requested_at", UTCDateTime()),
    ("forgotten_at", UTCDateTime()),
    ("forget_operation_id", sa.Uuid()),
    ("warnings", sa.JSON()),
)


def _sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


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


def _has_column(table: str, column: str) -> bool:
    return any(c["name"] == column for c in sa.inspect(op.get_bind()).get_columns(table))


def _has_index(table: str, name: str) -> bool:
    return any(i["name"] == name for i in sa.inspect(op.get_bind()).get_indexes(table))


def upgrade() -> None:
    op.create_table(
        "retention_policies",
        sa.Column(
            "stack_id",
            sa.Uuid(),
            sa.ForeignKey(
                "stacks.id", name=op.f("fk_retention_policies_stack_id_stacks"), ondelete="CASCADE"
            ),
            nullable=False,
        ),
        sa.Column("keep_last", sa.Integer(), nullable=False),
        sa.Column("daily", sa.Integer(), nullable=False),
        sa.Column("weekly", sa.Integer(), nullable=False),
        sa.Column("monthly", sa.Integer(), nullable=False),
        sa.Column("yearly", sa.Integer(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("stack_id", name=op.f("pk_retention_policies")),
    )
    op.create_table(
        "repository_check_state",
        sa.Column("target", sa.String(80), nullable=False),
        sa.Column(
            "repository_id",
            sa.Uuid(),
            sa.ForeignKey(
                "repositories.id",
                name=op.f("fk_repository_check_state_repository_id_repositories"),
                ondelete="CASCADE",
            ),
            nullable=True,
        ),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey(
                "destinations.id",
                name=op.f("fk_repository_check_state_destination_id_destinations"),
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("check_subset_next", sa.Integer(), nullable=False),
        sa.Column("subsets_done", sa.Integer(), nullable=False),
        sa.Column("cycle_started_at", UTCDateTime(), nullable=True),
        sa.Column("last_full_read_at", UTCDateTime(), nullable=True),
        sa.Column("last_check_at", UTCDateTime(), nullable=True),
        sa.Column("last_check_outcome", sa.String(16), nullable=True),
        sa.Column("last_check_detail", sa.JSON(), nullable=True),
        sa.Column("last_prune_at", UTCDateTime(), nullable=True),
        sa.Column("last_prune_outcome", sa.String(16), nullable=True),
        sa.Column("last_prune_detail", sa.JSON(), nullable=True),
        sa.Column("last_forget_at", UTCDateTime(), nullable=True),
        sa.Column("unlock_needed", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "last_check_outcome IN ('passed', 'errors', 'not_run')",
            name=op.f("ck_repository_check_state_last_check_outcome"),
        ),
        sa.CheckConstraint(
            "last_prune_outcome IN ('done', 'failed', 'skipped')",
            name=op.f("ck_repository_check_state_last_prune_outcome"),
        ),
        sa.PrimaryKeyConstraint("target", name=op.f("pk_repository_check_state")),
    )
    op.create_index(
        op.f("ix_repository_check_state_repository_id"),
        "repository_check_state",
        ["repository_id"],
    )
    op.create_index(
        op.f("ix_repository_check_state_destination_id"),
        "repository_check_state",
        ["destination_id"],
    )
    op.create_table(
        "unknown_snapshots",
        sa.Column(
            "repository_id",
            sa.Uuid(),
            sa.ForeignKey(
                "repositories.id",
                name=op.f("fk_unknown_snapshots_repository_id_repositories"),
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("snapshot_id", sa.String(64), nullable=False),
        sa.Column("snapshot_time", UTCDateTime(), nullable=True),
        sa.Column("hostname", sa.String(64), nullable=True),
        sa.Column("tags", sa.JSON(), nullable=True),
        sa.Column("paths", sa.JSON(), nullable=True),
        sa.Column("first_seen_at", UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", UTCDateTime(), nullable=False),
        sa.Column("acknowledged_at", UTCDateTime(), nullable=True),
        sa.Column("acknowledged_by", sa.String(64), nullable=True),
        sa.Column("removed_at", UTCDateTime(), nullable=True),
        sa.Column("removed_by", sa.String(64), nullable=True),
        sa.Column("gone_at", UTCDateTime(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_unknown_snapshots")),
        sa.UniqueConstraint(
            "repository_id",
            "snapshot_id",
            name=op.f("uq_unknown_snapshots_repository_id_snapshot_id"),
        ),
    )
    op.create_index(
        op.f("ix_unknown_snapshots_repository_id"), "unknown_snapshots", ["repository_id"]
    )
    op.create_table(
        "maintenance_passes",
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("window_at", UTCDateTime(), nullable=True),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("deadline_at", UTCDateTime(), nullable=True),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("done", sa.Integer(), nullable=False),
        sa.Column("deferred", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
        sa.Column("skipped", sa.Integer(), nullable=False),
        sa.Column("merged_windows", sa.Integer(), nullable=False),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "trigger IN ('window', 'late', 'manual')", name=op.f("ck_maintenance_passes_trigger")
        ),
        sa.CheckConstraint(
            "state IN ('waiting_for_rounds', 'running', 'done', 'incomplete')",
            name=op.f("ck_maintenance_passes_state"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_maintenance_passes")),
    )

    for name, type_ in COPY_COLUMNS:
        op.add_column("backup_copies", sa.Column(name, type_, nullable=True))
    op.create_index(
        "ix_backup_copies_live",
        "backup_copies",
        ["repository_id", "retention_time"],
        sqlite_where=sa.text(LIVE),
        postgresql_where=sa.text(LIVE),
    )
    # Shared with stage 10, which defines it the same way: column and index.
    if not _has_column("operations", "parent_id"):
        op.add_column("operations", sa.Column("parent_id", sa.Uuid(), nullable=True))
    if not _has_index("operations", op.f("ix_operations_parent_id")):
        op.create_index(op.f("ix_operations_parent_id"), "operations", ["parent_id"])
    op.add_column("operations", sa.Column("maintenance_pass_id", sa.Uuid(), nullable=True))

    if _sqlite():
        _sqlite_edit_table("operations", r"\bnode_id CHAR\(32\) NOT NULL,", "node_id CHAR(32),")
        _sqlite_edit_table(
            "backup_copies",
            re.escape(f"CHECK ({STATUS_OLD})"),
            f"CHECK ({STATUS_NEW})",
        )
    else:
        op.alter_column("operations", "node_id", existing_type=sa.Uuid(), nullable=True)
        op.drop_constraint(op.f("ck_backup_copies_status"), "backup_copies", type_="check")
        op.create_check_constraint(op.f("ck_backup_copies_status"), "backup_copies", STATUS_NEW)


def downgrade() -> None:
    # Rows that the older schema cannot hold: the central's own operations and copies in a
    # stage 9 state (their snapshots are gone or being removed).
    op.execute("DELETE FROM operations WHERE node_id IS NULL")
    op.execute(f"DELETE FROM backup_copies WHERE NOT ({STATUS_OLD})")  # noqa: S608 - constant
    if _sqlite():
        _sqlite_edit_table(
            "backup_copies",
            re.escape(f"CHECK ({STATUS_NEW})"),
            f"CHECK ({STATUS_OLD})",
        )
        _sqlite_edit_table("operations", r"\bnode_id CHAR\(32\),", "node_id CHAR(32) NOT NULL,")
    else:
        op.drop_constraint(op.f("ck_backup_copies_status"), "backup_copies", type_="check")
        op.create_check_constraint(op.f("ck_backup_copies_status"), "backup_copies", STATUS_OLD)
        op.alter_column("operations", "node_id", existing_type=sa.Uuid(), nullable=False)
    # Plain ALTER TABLE ... DROP COLUMN (SQLite 3.35 or later, PostgreSQL), never a rebuild.
    op.execute("ALTER TABLE operations DROP COLUMN maintenance_pass_id")
    # parent_id stays while stage 10 uses it (restore_id present); either revision may have
    # dropped it already when it was downgraded first.
    if not _has_column("operations", "restore_id"):
        if _has_index("operations", op.f("ix_operations_parent_id")):
            op.drop_index(op.f("ix_operations_parent_id"), table_name="operations")
        if _has_column("operations", "parent_id"):
            op.execute("ALTER TABLE operations DROP COLUMN parent_id")
    op.drop_index("ix_backup_copies_live", table_name="backup_copies")
    for name, _type in reversed(COPY_COLUMNS):
        op.execute(f"ALTER TABLE backup_copies DROP COLUMN {name}")
    op.drop_table("maintenance_passes")
    op.drop_index(op.f("ix_unknown_snapshots_repository_id"), table_name="unknown_snapshots")
    op.drop_table("unknown_snapshots")
    op.drop_index(
        op.f("ix_repository_check_state_destination_id"), table_name="repository_check_state"
    )
    op.drop_index(
        op.f("ix_repository_check_state_repository_id"), table_name="repository_check_state"
    )
    op.drop_table("repository_check_state")
    op.drop_table("retention_policies")
