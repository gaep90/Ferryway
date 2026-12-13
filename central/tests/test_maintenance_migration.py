"""Revision 0010 (stage 9) on a populated database: no row of the existing tables is lost (SQLite
edits the constraints in place, never rebuilding ``operations``), the new constraints hold, and
the downgrade restores the schema of revision 0009."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from ferryway_central.db import migrate

NODE = UUID("01930000-0000-7000-8000-0000000000a1")
STACK = UUID("01930000-0000-7000-8000-0000000000b1")
DEST = UUID("01930000-0000-7000-8000-0000000000c1")
REPO = UUID("01930000-0000-7000-8000-0000000000d1")
OP = UUID("01930000-0000-7000-8000-0000000000e1")
COPY = UUID("01930000-0000-7000-8000-0000000000f1")
GRANT = UUID("01930000-0000-7000-8000-0000000000f2")
NOW = datetime(2026, 12, 1, 2, 30, tzinfo=UTC)

COUNTED = (
    "operations",
    "operation_steps",
    "operation_logs",
    "resource_locks",
    "data_grants",
    "backup_copies",
)


def _time(at: datetime, engine: AsyncEngine) -> object:
    """A timestamp as raw SQL takes it (SQLite stores text)."""
    if engine.dialect.name == "sqlite":
        return at.strftime("%Y-%m-%d %H:%M:%S.%f")
    return at


def _id(value: UUID, engine: AsyncEngine) -> str:
    return value.hex if engine.dialect.name == "sqlite" else str(value)


async def _populate(engine: AsyncEngine) -> None:
    def i(v: UUID) -> str:
        return _id(v, engine)

    t = _time(NOW, engine)
    stmts = [
        (
            "INSERT INTO nodes (id, created_at, name, status, connected) "
            "VALUES (:id, :t, 'node-example', 'active', false)",
            {"id": i(NODE)},
        ),
        (
            "INSERT INTO stacks (id, created_at, node_id, key, name, kind, status, "
            "first_seen_at, last_seen_at, max_downtime_minutes, health_timeout_minutes, "
            "has_database_detected) VALUES (:id, :t, :n, 'compose:example', 'example', "
            "'compose', 'present', :t, :t, 30, 5, false)",
            {"id": i(STACK), "n": i(NODE)},
        ),
        (
            "INSERT INTO destinations (id, created_at, name, kind, role, params, root, enabled, "
            "status, updated_at) VALUES (:id, :t, 'local-example', 'local', 'primary', '{}', "
            "'ferryway', true, 'ok', :t)",
            {"id": i(DEST)},
        ),
        (
            "INSERT INTO repositories (id, created_at, stack_id, destination_id, path, status, "
            "updated_at) VALUES (:id, :t, :s, :d, 'repos/x', 'ready', :t)",
            {"id": i(REPO), "s": i(STACK), "d": i(DEST)},
        ),
        (
            "INSERT INTO operations (id, created_at, type, node_id, stack_id, status, "
            "requested_by, deadline_at, repository_id) VALUES (:id, :t, 'backup', :n, :s, "
            "'running', 'system', :t, :r)",
            {"id": i(OP), "n": i(NODE), "s": i(STACK), "r": i(REPO)},
        ),
        (
            "INSERT INTO operation_steps (operation_id, name, position, state) "
            "VALUES (:o, 'copy', 3, 'running')",
            {"o": i(OP)},
        ),
        (
            "INSERT INTO operation_logs (operation_id, seq, at, level, text) "
            "VALUES (:o, 1, :t, 'info', 'line')",
            {"o": i(OP)},
        ),
        (
            "INSERT INTO resource_locks (resource_type, resource_id, operation_id, mode, "
            "acquired_at) VALUES ('repository', :r, :o, 'shared', :t)",
            {"r": i(REPO), "o": i(OP)},
        ),
        (
            "INSERT INTO data_grants (id, created_at, operation_id, node_id, repository_id, "
            "mode, expires_at) VALUES (:id, :t, :o, :n, :r, 'write', :t)",
            {"id": i(GRANT), "o": i(OP), "n": i(NODE), "r": i(REPO)},
        ),
        (
            "INSERT INTO backup_copies (id, created_at, stack_id, repository_id, operation_id, "
            "node_id, kind, data_snapshot_id, complete, unreadable_count, status, "
            "meta_attempts, pinned) VALUES (:id, :t, :s, :r, :o, :n, 'scheduled', :snap, true, "
            "0, 'ok', 0, false)",
            {
                "id": i(COPY),
                "s": i(STACK),
                "r": i(REPO),
                "o": i(OP),
                "n": i(NODE),
                "snap": "1" * 64,
            },
        ),
    ]
    async with engine.begin() as conn:
        for sql, params in stmts:
            await conn.execute(text(sql), {"t": t, **params})


async def _counts(engine: AsyncEngine) -> dict[str, int]:
    async with engine.connect() as conn:
        return {
            name: int((await conn.execute(text(f"SELECT count(*) FROM {name}"))).scalar_one())  # noqa: S608
            for name in COUNTED
        }


async def test_upgrade_keeps_every_row_and_widens_constraints(engine: AsyncEngine) -> None:
    await migrate.run_command(engine, "upgrade", "0009")
    await _populate(engine)
    before = await _counts(engine)
    assert all(before.values())
    await migrate.run_command(engine, "upgrade", "0010")
    assert await _counts(engine) == before
    async with engine.connect() as conn:
        copy_op = (
            await conn.execute(
                text("SELECT operation_id FROM backup_copies WHERE id = :id"),
                {"id": _id(COPY, engine)},
            )
        ).scalar_one()
        assert copy_op is not None and str(copy_op).replace("-", "") == OP.hex
    t = _time(NOW, engine)
    async with engine.begin() as conn:
        # A central-side operation has no node.
        await conn.execute(
            text(
                "INSERT INTO operations (id, created_at, type, node_id, status, requested_by, "
                "deadline_at) VALUES (:id, :t, 'check', NULL, 'pending', 'system', :t)"
            ),
            {"id": _id(UUID("01930000-0000-7000-8000-0000000000e2"), engine), "t": t},
        )
        await conn.execute(
            text("UPDATE backup_copies SET status = 'forgotten' WHERE id = :id"),
            {"id": _id(COPY, engine)},
        )
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE backup_copies SET status = 'nonsense' WHERE id = :id"),
                {"id": _id(COPY, engine)},
            )
    # The stage 6 partial unique index still allows one open backup per stack only.
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO operations (id, created_at, type, node_id, stack_id, status, "
                    "requested_by, deadline_at) VALUES (:id, :t, 'backup', :n, :s, 'pending', "
                    "'system', :t)"
                ),
                {
                    "id": _id(UUID("01930000-0000-7000-8000-0000000000e3"), engine),
                    "t": _time(NOW + timedelta(minutes=1), engine),
                    "n": _id(NODE, engine),
                    "s": _id(STACK, engine),
                },
            )
    # Foreign keys are still enforced on operations.
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO operations (id, created_at, type, node_id, status, "
                    "requested_by, deadline_at) VALUES (:id, :t, 'inventory', :n, 'pending', "
                    "'system', :t)"
                ),
                {
                    "id": _id(UUID("01930000-0000-7000-8000-0000000000e4"), engine),
                    "t": t,
                    "n": _id(UUID("01930000-0000-7000-8000-0000000000ff"), engine),
                },
            )
    await migrate.run_command(engine, "downgrade", "0009")
    after = await _counts(engine)
    assert after["operations"] == before["operations"]  # the node-less one is removed
    assert after["backup_copies"] == 0  # the forgotten copy cannot be held by stage 6
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO operations (id, created_at, type, node_id, status, "
                    "requested_by, deadline_at) VALUES (:id, :t, 'check', NULL, 'pending', "
                    "'system', :t)"
                ),
                {"id": _id(UUID("01930000-0000-7000-8000-0000000000e5"), engine), "t": t},
            )
    await migrate.run_command(engine, "upgrade", "head")
