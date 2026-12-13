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
from tests.test_maintenance_migration import NODE, NOW, STACK, _counts, _id, _populate, _time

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
