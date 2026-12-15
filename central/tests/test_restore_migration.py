"""Revision 0011 (stage 10) on a populated database: no row is lost, the shared
``operations.parent_id`` column of revision 0010 is reused (never added twice, never dropped by
this revision's downgrade), the one-open-restore index holds, and the downgrade gives back the
schema of revision 0010 exactly."""

from uuid import UUID

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from ferryway_central.db import migrate
from tests.test_maintenance_migration import (
    COPY,
    NODE,
    NOW,
    STACK,
    _counts,
    _id,
    _populate,
    _time,
)

RESTORE_OP = UUID("01930000-0000-7000-8000-0000000000e6")
SECOND_OP = UUID("01930000-0000-7000-8000-0000000000e7")
STAGE10_TABLES = {"restores", "stack_key_claims", "stack_node_history"}


async def _schema(engine: AsyncEngine) -> dict[str, object]:
    def read(conn: object) -> dict[str, object]:
        insp = inspect(conn)
        tables = set(insp.get_table_names())
        return {
            "tables": tables,
            "operations": sorted(c["name"] for c in insp.get_columns("operations")),
            "operation_indexes": sorted(str(i["name"]) for i in insp.get_indexes("operations")),
            "copies": sorted(c["name"] for c in insp.get_columns("backup_copies")),
        }

    async with engine.connect() as conn:
        return await conn.run_sync(read)


async def _insert_restore(engine: AsyncEngine, op_id: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO operations (id, created_at, type, node_id, stack_id, status, "
                "requested_by, deadline_at) VALUES (:id, :t, 'restore', :n, :s, 'running', "
                "'system', :t)"
            ),
            {
                "id": _id(op_id, engine),
                "t": _time(NOW, engine),
                "n": _id(NODE, engine),
                "s": _id(STACK, engine),
            },
        )


async def test_upgrade_reuses_parent_id_and_downgrade_gives_back_0010(
    engine: AsyncEngine,
) -> None:
    await migrate.run_command(engine, "upgrade", "0009")
    await _populate(engine)
    await migrate.run_command(engine, "upgrade", "0010")
    at_0010 = await _schema(engine)
    assert "parent_id" in at_0010["operations"]  # type: ignore[operator]
    before = await _counts(engine)

    await migrate.run_command(engine, "upgrade", "0011")
    assert await _counts(engine) == before
    head = await _schema(engine)
    assert head["tables"] >= STAGE10_TABLES  # type: ignore[operator]
    assert head["operations"].count("parent_id") == 1  # type: ignore[attr-defined]
    assert "restore_id" in head["operations"]  # type: ignore[operator]
    assert "ix_operations_parent_id" in head["operation_indexes"]  # type: ignore[operator]
    assert "restore_id" in head["copies"]  # type: ignore[operator]

    # At most one open restore per stack.
    await _insert_restore(engine, RESTORE_OP)
    with pytest.raises(IntegrityError):
        await _insert_restore(engine, SECOND_OP)

    await migrate.run_command(engine, "downgrade", "0010")
    assert await _schema(engine) == at_0010
    counts = await _counts(engine)
    assert counts["operations"] == before["operations"] + 1  # the restore row stays

    # Up again, then below 0010: revision 0010's downgrade now drops parent_id itself.
    await migrate.run_command(engine, "upgrade", "head")
    await migrate.run_command(engine, "downgrade", "0009")
    below = await _schema(engine)
    assert "parent_id" not in below["operations"]  # type: ignore[operator]
    assert "ix_operations_parent_id" not in below["operation_indexes"]  # type: ignore[operator]
    await migrate.run_command(engine, "upgrade", "head")


async def test_from_0008_to_head_and_back(engine: AsyncEngine) -> None:
    await migrate.run_command(engine, "upgrade", "0008")
    at_0008 = await _schema(engine)
    await migrate.run_command(engine, "upgrade", "head")
    assert (await _schema(engine))["tables"] >= STAGE10_TABLES  # type: ignore[operator]
    await migrate.run_command(engine, "downgrade", "0008")
    assert await _schema(engine) == at_0008


RESTORE = UUID("01930000-0000-7000-8000-0000000000e8")


async def _restore_copy_id(engine: AsyncEngine) -> object:
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text("SELECT copy_id FROM restores WHERE id = :id"), {"id": _id(RESTORE, engine)}
            )
        ).scalar_one()


async def test_0012_keeps_the_copy_link_of_restores(engine: AsyncEngine) -> None:
    """Revision 0012 adds ``backup_copies.definition_only`` in place: a rebuild of the table
    would clear ``restores.copy_id`` on SQLite (``ON DELETE SET NULL`` with foreign keys on)."""
    await migrate.run_command(engine, "upgrade", "0011")
    await _populate(engine)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO restores (id, created_at, state, mode, stack_id, copy_id, "
                "data_snapshot_id, target_node_id, created_by, expires_at, items, "
                "confirm_overwrite_files, skip_safety_copy, accepted_warnings, data_written) "
                "VALUES (:id, :t, 'ready', 'in_place', :s, :c, :snap, :n, 'admin-example', :t, "
                "'[]', false, false, '[]', false)"
            ),
            {
                "id": _id(RESTORE, engine),
                "t": _time(NOW, engine),
                "s": _id(STACK, engine),
                "c": _id(COPY, engine),
                "snap": "1" * 64,
                "n": _id(NODE, engine),
            },
        )
    linked = await _restore_copy_id(engine)
    assert linked is not None
    before = await _counts(engine)

    await migrate.run_command(engine, "upgrade", "0012")
    assert await _restore_copy_id(engine) == linked
    assert await _counts(engine) == before
    async with engine.connect() as conn:
        flag = (
            await conn.execute(
                text("SELECT definition_only FROM backup_copies WHERE id = :id"),
                {"id": _id(COPY, engine)},
            )
        ).scalar_one()
    assert not flag

    await migrate.run_command(engine, "downgrade", "0011")
    assert await _restore_copy_id(engine) == linked
    assert await _counts(engine) == before
    assert "definition_only" not in (await _schema(engine))["copies"]  # type: ignore[operator]
    await migrate.run_command(engine, "upgrade", "head")
    assert await _restore_copy_id(engine) == linked
