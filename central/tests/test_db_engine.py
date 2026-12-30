"""The SQLite connection open is shielded: a caller cancelled while ``aiosqlite`` opens a
connection does not leave that connection open (it is closed when it arrives). A connection
terminated by a cancelled caller does not leave a close waiting forever."""

import asyncio
import sqlite3
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from sqlalchemy import column, event, insert, table, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from ferryway_central.db import engine as db_engine


class SlowConnection:
    """Stands in for ``aiosqlite.Connection``: opens when told to, records ``stop``. Events and
    no delays: after a stall of the loop two timers are due at once, in either order."""

    def __init__(self) -> None:
        self.opening = asyncio.Event()
        self.may_open = asyncio.Event()
        self.stopped = asyncio.Event()

    def __await__(self) -> Generator[Any, None, "SlowConnection"]:
        self.opening.set()
        yield from self.may_open.wait().__await__()
        return self

    def stop(self) -> None:
        self.stopped.set()


async def test_open_returns_the_connection() -> None:
    conn = SlowConnection()
    conn.may_open.set()
    assert await db_engine._open_shielded(conn) is conn  # type: ignore[arg-type]
    assert not conn.stopped.is_set()


async def test_connection_of_a_cancelled_open_is_closed() -> None:
    conn = SlowConnection()
    waiter = asyncio.ensure_future(db_engine._open_shielded(conn))  # type: ignore[arg-type]
    await conn.opening.wait()
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert waiter.cancelled()
    assert not conn.stopped.is_set()  # still opening
    conn.may_open.set()
    await asyncio.wait_for(conn.stopped.wait(), 5)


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
    already begun (in-process order, not SQLite's busy polling). Checked by how many
    transactions pass it, not by seconds: those depend on the disk (each commit is synced)."""
    eng = await _table(tmp_path / "busy.sqlite")
    stop = False
    done = 0

    async def busy() -> None:
        nonlocal done
        while not stop:
            async with eng.begin() as conn:
                await conn.exec_driver_sql("INSERT INTO t VALUES (1)")
                await asyncio.sleep(0.02)  # a slow event loop between two statements
            done += 1

    # The three connections are open before anything is counted: opening one comes before the
    # queue and takes its time on a loaded machine.
    async with eng.connect(), eng.connect(), eng.connect():
        pass
    passed: list[int] = []
    loopers = [asyncio.ensure_future(busy()) for _ in range(2)]
    try:
        for _ in range(5):
            await asyncio.sleep(0.1)
            before = done
            async with eng.begin() as conn:
                await conn.exec_driver_sql("INSERT INTO t VALUES (2)")
                passed.append(done - before)
    finally:
        stop = True
        await asyncio.gather(*loopers, return_exceptions=True)
        await eng.dispose()
    # One finishing, one per looper already in the queue.
    assert max(passed) <= 3, f"transactions let through before the waiting one: {passed}"


async def _table(path: Path) -> AsyncEngine:
    eng = db_engine.create_engine(f"sqlite+aiosqlite:///{path}")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("CREATE TABLE t (x INTEGER)")
    return eng


@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_the_gate_opens_after_the_end_of_the_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    """The next transaction begins only when the ``COMMIT`` or ``ROLLBACK`` of the last one has
    run: let in while a commit still syncs, it would poll SQLite's lock instead of queueing."""
    eng = await _table(tmp_path / "order.sqlite")
    steps: list[str] = []
    original = getattr(aiosqlite.Connection, end)

    async def slow(self: aiosqlite.Connection) -> None:
        await asyncio.sleep(0.05)
        await original(self)
        steps.append(end)

    monkeypatch.setattr(aiosqlite.Connection, end, slow)

    def sent(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement == "BEGIN IMMEDIATE":
            steps.append("begin")

    async def second() -> None:
        async with eng.connect() as conn:
            await conn.exec_driver_sql("INSERT INTO t VALUES (2)")

    first = await eng.connect()
    try:
        await first.exec_driver_sql("INSERT INTO t VALUES (1)")
        event.listen(eng.sync_engine, "before_cursor_execute", sent)
        task = asyncio.ensure_future(second())
        await asyncio.sleep(0.05)
        assert steps == []
        await getattr(first, end)()
        await task
    finally:
        await first.close()
        await eng.dispose()
    assert steps[:2] == [end, "begin"]


async def test_read_session_neither_waits_for_a_writer_nor_writes(tmp_path: Path) -> None:
    """A read-only session reads the last commit while a write transaction is open, in every
    transaction of the session, and refuses to write."""
    eng = await _table(tmp_path / "reads.sqlite")
    factory = db_engine.create_session_factory(eng)
    count = text("SELECT count(*) FROM t")
    row = table("t", column("x"))
    try:
        async with factory() as writer, db_engine.read_session(factory) as reader:
            await writer.execute(insert(row).values(x=1))
            for _ in range(2):  # the second transaction of the session reads only as well
                assert await asyncio.wait_for(reader.scalar(count), 2) == 0
                await reader.commit()
            await writer.commit()
            assert await reader.scalar(count) == 1
            with pytest.raises(db_engine.ReadOnlyTransactionError):
                await reader.execute(insert(row).values(x=2))
    finally:
        await eng.dispose()


async def test_a_refused_transaction_says_who_kept_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The words "database is locked" do not tell which task held it, nor for how long."""
    monkeypatch.setattr(db_engine, "SQLITE_BUSY_TIMEOUT_MS", 200)
    engine = db_engine.create_engine(f"sqlite+aiosqlite:///{tmp_path / 'busy.db'}")

    async def slow_writer(held: asyncio.Event, end: asyncio.Event) -> None:
        async with engine.begin():
            held.set()
            await end.wait()

    held, end = asyncio.Event(), asyncio.Event()
    writer = asyncio.create_task(slow_writer(held, end))
    try:
        await held.wait()
        with pytest.raises(OperationalError, match="database is locked"):
            async with engine.begin():
                pass
    finally:
        end.set()
        await writer
        await engine.dispose()
    [line] = [r.getMessage() for r in caplog.records if "write transaction" in r.getMessage()]
    assert "slow_writer" in line


async def test_a_long_transaction_says_where_its_time_went(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(db_engine, "LONG_TRANSACTION_S", 0.2)
    engine = db_engine.create_engine(f"sqlite+aiosqlite:///{tmp_path / 'ferryway.db'}")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        assert "stayed open" not in caplog.text

        db_engine.name_transactions("POST /api/things/{thing_id}")
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 'a-value-of-the-user'"))
            await asyncio.sleep(0.3)
    finally:
        await engine.dispose()
    (line,) = [r.getMessage() for r in caplog.records if "stayed open" in r.getMessage()]
    assert "POST /api/things/{thing_id}" in line
    assert "statements 0.0 s, commit 0.0 s, the rest 0.3 s" in line
    assert "a-value-of-the-user" not in line


async def test_a_name_stays_with_its_own_task(tmp_path: Path) -> None:
    async def background() -> str:
        return db_engine._task_name()

    db_engine.name_transactions("POST /api/things")
    assert db_engine._task_name() == "POST /api/things"
    assert "background" in await asyncio.create_task(background())
