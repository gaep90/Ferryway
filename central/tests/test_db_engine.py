"""The SQLite connection open is shielded: a caller cancelled while ``aiosqlite`` opens a
connection does not leave that connection open (it is closed when it arrives)."""

import asyncio
from collections.abc import Generator
from typing import Any

import pytest

from ferryway_central.db import engine as db_engine


class SlowConnection:
    """Stands in for ``aiosqlite.Connection``: opens after a delay, records ``stop``."""

    def __init__(self) -> None:
        self.stopped = False

    def __await__(self) -> Generator[Any, None, "SlowConnection"]:
        yield from asyncio.sleep(0.05).__await__()
        return self

    def stop(self) -> None:
        self.stopped = True


async def test_open_returns_the_connection() -> None:
    conn = SlowConnection()
    assert await db_engine._open_shielded(conn) is conn  # type: ignore[arg-type]
    assert not conn.stopped


async def test_connection_of_a_cancelled_open_is_closed() -> None:
    conn = SlowConnection()
    waiter = asyncio.ensure_future(db_engine._open_shielded(conn))  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert waiter.cancelled()
    assert not conn.stopped  # still opening
    await asyncio.sleep(0.1)
    assert conn.stopped


async def test_sqlite_engine_uses_the_shielded_open(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[object] = []
    real = db_engine._open_shielded

    async def counting(conn: Any) -> Any:
        opened.append(conn)
        return await real(conn)

    monkeypatch.setattr(db_engine, "_open_shielded", counting)
    eng = db_engine.create_engine(f"sqlite+aiosqlite:///{tmp_path / 'x.sqlite'}")
    try:
        async with eng.connect() as conn:
            assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1
    finally:
        await eng.dispose()
    assert len(opened) == 1
