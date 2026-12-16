"""The SQLite connection open is shielded: a caller cancelled while ``aiosqlite`` opens a
connection does not leave that connection open (it is closed when it arrives). A connection
terminated by a cancelled caller does not leave a close waiting forever."""

import asyncio
import sqlite3
import threading
from collections.abc import Generator
from pathlib import Path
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


def _graceful_closes() -> list[asyncio.Task[Any]]:
    return [
        task for task in asyncio.all_tasks() if "_terminate_graceful_close" in repr(task.get_coro())
    ]


async def _cancel_during_terminate(path: Path, graceful_first: bool) -> int:
    """A writer waits for the write lock and is cancelled until SQLAlchemy terminates its
    connection with a shielded graceful close; then the writer and that close are both
    cancelled. Returns how many of the two are still pending after the busy timeout."""
    eng = db_engine.create_engine(f"sqlite+aiosqlite:///{path}")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE t (x INTEGER)")
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")

    async def write() -> None:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("INSERT INTO t VALUES (1)")

    writer = asyncio.ensure_future(write())
    try:
        await asyncio.sleep(1.0)  # the writer waits in BEGIN IMMEDIATE (busy timeout 3 s)
        writer.cancel()
        await asyncio.sleep(0.1)
        writer.cancel()  # the reset fails: the connection is terminated
        closes = _graceful_closes()
        for _ in range(100):
            if closes:
                break
            await asyncio.sleep(0.02)
            closes = _graceful_closes()
        assert len(closes) == 1
        first, second = (closes[0], writer) if graceful_first else (writer, closes[0])
        first.cancel()
        await asyncio.sleep(0)
        second.cancel()
        _, pending = await asyncio.wait({writer, *closes}, timeout=10)
    finally:
        holder.rollback()
        holder.close()
    if not pending:
        await eng.dispose()
    return len(pending)


@pytest.mark.parametrize("graceful_first", [False, True])
def test_cancelled_terminate_does_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graceful_first: bool
) -> None:
    # Runs on its own event loop in a thread: before the fix the close never ended and the
    # loop could not be closed, which would hang the test session instead of failing it.
    monkeypatch.setattr(db_engine, "SQLITE_BUSY_TIMEOUT_MS", 3000)
    result: list[int | BaseException] = []

    def run() -> None:
        loop = asyncio.new_event_loop()
        try:
            result.append(
                loop.run_until_complete(
                    _cancel_during_terminate(tmp_path / "lock.sqlite", graceful_first)
                )
            )
        except BaseException as error:  # reported by the test below
            result.append(error)
        else:
            loop.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(45)
    assert not thread.is_alive()
    assert result == [0]


async def test_a_waiting_transaction_is_not_starved(tmp_path: Path) -> None:
    """Every transaction takes the write lock (``BEGIN IMMEDIATE``). Busy tasks that begin
    their next transaction as soon as the last one commits must not keep a waiting one out
    until the busy timeout ("database is locked"): it gets its turn after the transactions
    already begun (in-process order, not SQLite's busy polling)."""
    eng = db_engine.create_engine(f"sqlite+aiosqlite:///{tmp_path / 'busy.sqlite'}")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE t (x INTEGER)")
    stop = False

    async def busy() -> None:
        while not stop:
            async with eng.begin() as conn:
                await conn.exec_driver_sql("INSERT INTO t VALUES (1)")
                await asyncio.sleep(0.02)  # a slow event loop between two statements

    loopers = [asyncio.ensure_future(busy()) for _ in range(2)]
    try:
        await asyncio.sleep(0.2)
        loop = asyncio.get_running_loop()
        started = loop.time()
        async with eng.begin() as conn:
            await conn.exec_driver_sql("INSERT INTO t VALUES (2)")
        waited = loop.time() - started
    finally:
        stop = True
        await asyncio.gather(*loopers, return_exceptions=True)
        await eng.dispose()
    assert waited < 1.0, f"waited {waited:.2f} s for the write lock"
