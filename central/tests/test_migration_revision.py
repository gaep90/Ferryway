"""Revision ``stack_migrations`` (phase 2) on a populated database: no row is lost, links of
restores to copies survive (no table rebuild), at most one open migration per stack, and the
downgrade gives back the schema of the revision before it exactly. Revisions are named by their
file, not by their number: phase 2's move each time ``main`` gets one."""

import json
import runpy
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from ferryway_central.db import migrate, migrations
from tests.test_maintenance_migration import COPY, NODE, NOW, STACK, _counts, _id, _populate, _time


def _revision(name: str) -> tuple[str, str]:
    """The revision of ``<number>_<name>.py`` and the one before it."""
    [path] = (Path(migrations.__path__[0]) / "versions").glob(f"*_{name}.py")
    module = runpy.run_path(str(path))
    return module["revision"], module["down_revision"]


STACK_MIGRATIONS, BEFORE = _revision("stack_migrations")
PORTAINER_ROUTES, _ = _revision("portainer_routes_backup")

MIG_1 = UUID("01930000-0000-7000-8000-0000000000f1")
MIG_2 = UUID("01930000-0000-7000-8000-0000000000f2")
MIG_3 = UUID("01930000-0000-7000-8000-0000000000f3")


async def _schema(engine: AsyncEngine) -> dict[str, object]:
    def read(conn: object) -> dict[str, object]:
        insp = inspect(conn)
        return {
            "tables": sorted(insp.get_table_names()),
            "nodes": sorted(c["name"] for c in insp.get_columns("nodes")),
            "operations": sorted(c["name"] for c in insp.get_columns("operations")),
            "operation_indexes": sorted(str(i["name"]) for i in insp.get_indexes("operations")),
            "copies": sorted(c["name"] for c in insp.get_columns("backup_copies")),
            "claims": sorted(c["name"] for c in insp.get_columns("stack_key_claims")),
        }

    async with engine.connect() as conn:
        return await conn.run_sync(read)


async def _insert(engine: AsyncEngine, mig: UUID, state: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO stack_migrations (id, created_at, updated_at, state, stack_id, "
                "origin_node_id, target_node_id, created_by, items, choices, generation) "
                "VALUES (:id, :t, :t, :state, :s, :n, :n, 'admin-example', '[]', '{}', 0)"
            ),
            {
                "id": _id(mig, engine),
                "t": _time(NOW, engine),
                "state": state,
                "s": _id(STACK, engine),
                "n": _id(NODE, engine),
            },
        )


async def test_stack_migrations_up_and_down_on_a_populated_database(engine: AsyncEngine) -> None:
    await migrate.run_command(engine, "upgrade", BEFORE)
    await _populate(engine)
    at_before = await _schema(engine)
    before = await _counts(engine)

    await migrate.run_command(engine, "upgrade", STACK_MIGRATIONS)
    assert await _counts(engine) == before
    head = await _schema(engine)
    assert "stack_migrations" in head["tables"]  # type: ignore[operator]
    assert "agent_operation_types" in head["nodes"]  # type: ignore[operator]
    assert "migration_id" in head["operations"]  # type: ignore[operator]
    assert "ix_operations_migration_id" in head["operation_indexes"]  # type: ignore[operator]
    for column in ("migration_id", "hot", "image_refs"):
        assert column in head["copies"]  # type: ignore[operator]
    assert "migration_id" in head["claims"]  # type: ignore[operator]
    async with engine.connect() as conn:
        hot = (
            await conn.execute(
                text("SELECT hot FROM backup_copies WHERE id = :id"), {"id": _id(COPY, engine)}
            )
        ).scalar_one()
    assert not hot

    # At most one open migration per stack; final ones do not count.
    await _insert(engine, MIG_1, "closed")
    await _insert(engine, MIG_2, "precopied")
    with pytest.raises(IntegrityError):
        await _insert(engine, MIG_3, "checking")
    with pytest.raises(IntegrityError):
        await _insert(engine, MIG_3, "not_a_state")

    await migrate.run_command(engine, "downgrade", BEFORE)
    assert await _schema(engine) == at_before
    assert await _counts(engine) == before
    await migrate.run_command(engine, "upgrade", "head")


async def test_stack_migrations_drops_network_settings_stored_in_clear(engine: AsyncEngine) -> None:
    """An operation of an earlier build of the revision, kept by a downgrade."""
    await migrate.run_command(engine, "upgrade", BEFORE)
    await _populate(engine)
    network = {"spec": {"name": "proxy-example", "driver": "bridge"}, "external": True}
    result = {"failure": "none", "networks": [{**network, "spec_b64": "dGVzdC1vbmx5"}]}
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE operations SET type = 'migration.source.check', result = :r"),
            {"r": json.dumps(result)},
        )
    await migrate.run_command(engine, "upgrade", STACK_MIGRATIONS)
    async with engine.connect() as conn:
        found = (await conn.execute(text("SELECT result FROM operations"))).scalars().all()
    assert found
    for value in found:
        value = json.loads(value) if isinstance(value, str) else value
        assert value == {"failure": "none", "networks": [network]}


async def test_portainer_routes_up_and_down_on_a_populated_database(engine: AsyncEngine) -> None:
    def columns(conn: Any) -> dict[str, list[str]]:
        insp = inspect(conn)
        return {t: sorted(c["name"] for c in insp.get_columns(t)) for t in insp.get_table_names()}

    async def read() -> dict[str, list[str]]:
        async with engine.connect() as conn:
            return await conn.run_sync(columns)

    await migrate.run_command(engine, "upgrade", BEFORE)
    await _populate(engine)
    await migrate.run_command(engine, "upgrade", STACK_MIGRATIONS)
    await _insert(engine, MIG_1, "precopied")
    earlier, before = await read(), await _counts(engine)

    await migrate.run_command(engine, "upgrade", PORTAINER_ROUTES)
    now = await read()
    assert set(now) - set(earlier) == {"portainer_backup_settings", "portainer_backups"}
    for table in ("stack_migrations", "restores"):
        assert set(now[table]) - set(earlier[table]) == {"origin_auto_update", "updates_state"}
    assert await _counts(engine) == before
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT origin_auto_update, updates_state FROM stack_migrations")
            )
        ).one()
    assert tuple(row) == (None, None)

    await migrate.run_command(engine, "downgrade", STACK_MIGRATIONS)
    assert await read() == earlier
    assert await _counts(engine) == before
    await migrate.run_command(engine, "upgrade", "head")
