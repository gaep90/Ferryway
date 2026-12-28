"""Async engine and session factory (SQLAlchemy 2, ``aiosqlite`` or ``psycopg``).

SQLite connections get ``journal_mode=WAL``, ``foreign_keys=ON``, ``secure_delete=ON`` and a
busy timeout. The pysqlite implicit transaction handling is replaced by an explicit
``BEGIN IMMEDIATE`` so DDL in migrations is transactional and SAVEPOINT works, as recommended in
https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#serializable-isolation-savepoints-transactional-ddl
``IMMEDIATE`` takes the write lock when the transaction starts: transactions that read and then
write are serialised (waiting up to the busy timeout) instead of failing with
``SQLITE_BUSY_SNAPSHOT`` when another connection committed in between. Keep slow work (password
hashing) outside transactions. A read-only transaction asks for a deferred ``BEGIN`` with the
execution option :data:`SQLITE_READ_ONLY` instead (:func:`read_session`): in WAL mode it reads
one consistent snapshot of the last commit without holding the write lock nor waiting for it
(https://www.sqlite.org/isolation.html, https://www.sqlite.org/wal.html#concurrency). Use it for
every request, lookup or periodic check that only reads: with the write lock each of them waits
behind every other transaction, and on a loaded machine those queues add up to seconds. An
INSERT, UPDATE, DELETE or DDL statement in such a transaction is refused
(:class:`ReadOnlyTransactionError`, also on PostgreSQL, where the option changes nothing else).

A task cancelled while ``aiosqlite`` opens a connection (a service stopped at shutdown) would
drop the connection the worker thread opened anyway, unclosed (``ResourceWarning`` when it is
collected): the open is shielded, and a connection that arrives after the cancellation is
closed (:func:`_sqlite_connect`).

``aiosqlite`` stops its worker thread with a sentinel queued by ``Connection.stop``; the thread
exits on the first one, and ``Connection.close`` always awaits the future of a new one. When
SQLAlchemy terminates a connection whose caller is cancelled (``AsyncAdapt_terminate``), the
caller queues a stop (force close) while a shielded graceful close is still waiting behind a
running statement; if that close is then cancelled too, it queues a second stop behind the
first and awaits it forever, and the event loop never finishes shutting down. The connection
class used here (:class:`_Connection`) queues one stop only: a later ``stop`` returns the
future of the first one, so ``close`` waits until the worker thread has ended and never on a
stop the thread will not read.

SQLite's busy handler is not a queue: a waiting connection polls (up to every 100 ms) and only
gets the write lock if it is free at that instant. Since every transaction takes the write lock,
a few tasks that begin their next transaction as soon as the last one commits can keep another
one out until its busy timeout ("database is locked"), all the more on a loaded machine where
each transaction holds the lock longer. The transactions of one engine therefore queue for an
in-process first-come first-served gate (:class:`_WriteGate`) before ``BEGIN IMMEDIATE``, held
until their ``COMMIT`` or ``ROLLBACK`` has run; SQLite's own wait is left for other processes (the
``recover`` tool). SQLAlchemy's ``commit`` and ``rollback`` events fire before the statement is
sent (``Connection._commit_impl``), and a ``COMMIT`` includes an fsync: a gate released there
would let the next transaction in while the lock is still taken, back to SQLite's polling. The
release is therefore part of the dialect's ``do_commit`` and ``do_rollback``. The read-only
deferred ``BEGIN`` does not queue.

Statement parameters are never put into exception messages (``hide_parameters``): they can be
password hashes, encrypted secrets or token hashes, and errors end up in logs.
"""

import asyncio
import contextlib
import logging
import sqlite3
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
from sqlalchemy import event, exc
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry
from sqlalchemy.util import await_only

log = logging.getLogger(__name__)

SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_READ_ONLY = "ferryway_sqlite_read_only"
"""Execution option: begin the transaction with a deferred ``BEGIN`` (reads only)."""


class ReadOnlyTransactionError(RuntimeError):
    """A write was attempted in a read-only transaction (a bug in the caller)."""


def is_sqlite(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def _sqlite_on_connect(dbapi_connection: Any, _record: ConnectionPoolEntry) -> None:
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA secure_delete=ON")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    finally:
        cursor.close()


class _Connection(aiosqlite.Connection):
    """``aiosqlite.Connection`` whose ``stop`` is idempotent (see the module doc)."""

    _stop_future: "asyncio.Future[Any] | None" = None

    def stop(self) -> "asyncio.Future[Any] | None":
        if not self._running:
            # A stop is already queued and the worker thread ends on it: wait for that one.
            return self._stop_future
        self._stop_future = super().stop()
        return self._stop_future


def _close_orphan(task: "asyncio.Task[aiosqlite.Connection]") -> None:
    """A connection opened for a caller that was cancelled meanwhile: close it (``stop`` closes
    the sqlite3 connection in the worker thread)."""
    if not task.cancelled() and task.exception() is None:
        task.result().stop()


async def _open_shielded(conn: aiosqlite.Connection) -> aiosqlite.Connection:
    async def open_() -> aiosqlite.Connection:
        return await conn

    task = asyncio.ensure_future(open_())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_close_orphan)
        raise


def _sqlite_connect(*args: Any, **kwargs: Any) -> Awaitable[aiosqlite.Connection]:
    """``aiosqlite.connect`` as SQLAlchemy calls it (``async_creator_fn``), with the open
    shielded from cancellation (see the module doc)."""
    conn = aiosqlite.connect(*args, **kwargs)
    conn.__class__ = _Connection  # same state, idempotent stop; the thread is not started yet
    thread = getattr(conn, "_thread", None)
    if thread is not None:
        thread.daemon = True  # as SQLAlchemy's own connect does
    return _open_shielded(conn)


_GATE_HELD = "ferryway_write_gate"
"""Key in a pooled connection's ``info``: the gate lock it holds, with that lock's loop."""


class _WriteGate:
    """First-come first-served order of the write transactions of one engine (module doc);
    one lock per event loop."""

    def __init__(self) -> None:
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        self._guard = threading.Lock()
        self._holder: tuple[str, float] | None = None

    def lock(self, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        with self._guard:
            lock = self._locks.get(loop)
            if lock is None:
                lock = self._locks[loop] = asyncio.Lock()
            return lock

    def begin(self, conn: Connection) -> None:
        if conn.get_execution_options().get(SQLITE_READ_ONLY):
            conn.exec_driver_sql("BEGIN DEFERRED")
            return
        loop = asyncio.get_running_loop()
        lock = self.lock(loop)
        timeout = SQLITE_BUSY_TIMEOUT_MS / 1000
        try:
            await_only(asyncio.wait_for(lock.acquire(), timeout))
        except TimeoutError:
            # As SQLite itself would answer after its busy timeout. That answer does not tell
            # who kept the database: a line in the log does.
            if self._holder is not None:
                who, since = self._holder
                log.warning(
                    "a write transaction waited %.1f s and gave up: the current one, of %s, "
                    "has been open for %.1f s",
                    timeout,
                    who,
                    time.monotonic() - since,
                )
            raise exc.OperationalError(
                "BEGIN IMMEDIATE", None, sqlite3.OperationalError("database is locked")
            ) from None
        self._holder = (_task_name(), time.monotonic())
        info = conn.info
        info[_GATE_HELD] = (loop, lock)
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        except BaseException:
            _release(info)
            raise


def _task_name() -> str:
    """The function the current task runs: a name in the code, no data."""
    task = asyncio.current_task()
    coro = task.get_coro() if task is not None else None
    return getattr(coro, "__qualname__", None) or "an unnamed task"


def _release(info: dict[Any, Any]) -> None:
    """Release the gate held by the connection whose ``info`` this is, if any."""
    held = info.pop(_GATE_HELD, None)
    if held is None:
        return
    loop, lock = held
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        lock.release()
    elif not loop.is_closed():  # a connection finalised outside its loop (garbage collected)
        loop.call_soon_threadsafe(lock.release)


def _then_release(end: Callable[[Any], None]) -> Callable[[Any], None]:
    """``do_commit`` or ``do_rollback`` of a dialect, releasing the gate once it has run (see
    the module doc)."""

    def run(dbapi_connection: Any) -> None:
        try:
            end(dbapi_connection)
        finally:
            # The dialect's own look at a new connection comes without ``info``: no gate there.
            with contextlib.suppress(NotImplementedError):
                _release(dbapi_connection.info)

    return run


def _release_record(_dbapi_connection: Any, record: ConnectionPoolEntry) -> None:
    _release(record.info)


def _release_on_invalidate(
    _dbapi_connection: Any, record: ConnectionPoolEntry, _error: BaseException | None
) -> None:
    _release(record.info)


def _refuse_writes(
    conn: Connection, _cursor: Any, _statement: str, _parameters: Any, context: Any, _many: bool
) -> None:
    if (
        context is not None
        and (context.isinsert or context.isupdate or context.isdelete or context.isddl)
        and conn.get_execution_options().get(SQLITE_READ_ONLY)
    ):
        raise ReadOnlyTransactionError("write in a read-only transaction")


def create_engine(url: str, **kwargs: Any) -> AsyncEngine:
    """Create the async engine for ``url`` with the per-dialect connection setup."""
    kwargs.setdefault("hide_parameters", True)
    if is_sqlite(url):
        connect_args = {"async_creator_fn": _sqlite_connect, **kwargs.get("connect_args", {})}
        kwargs["connect_args"] = connect_args
    engine = create_async_engine(url, pool_pre_ping=not is_sqlite(url), **kwargs)
    event.listen(engine.sync_engine, "before_cursor_execute", _refuse_writes)
    if is_sqlite(url):
        event.listen(engine.sync_engine, "connect", _sqlite_on_connect)
        gate = _WriteGate()
        event.listen(engine.sync_engine, "begin", gate.begin)
        dialect: Any = engine.sync_engine.dialect  # this engine's own instance
        dialect.do_commit = _then_release(dialect.do_commit)
        dialect.do_rollback = _then_release(dialect.do_rollback)
        # Ends of a transaction without commit or rollback (a terminated connection).
        # Listeners with the exact signature of each event (SQLAlchemy reads their arguments).
        pool = engine.sync_engine.pool
        event.listen(pool, "invalidate", _release_on_invalidate)
        event.listen(pool, "soft_invalidate", _release_on_invalidate)
        for name in ("checkin", "close", "detach"):
            event.listen(pool, name, _release_record)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory; objects stay usable after commit (``expire_on_commit=False``)."""
    return async_sessionmaker(engine, expire_on_commit=False)


def read_session(factory: async_sessionmaker[AsyncSession]) -> AsyncSession:
    """A session of ``factory`` whose transactions only read: on SQLite they neither take nor
    wait for the write lock (see the module doc). Queries do not flush, so values a view fills
    in on loaded rows (missing retention times) stay in memory."""
    engine: AsyncEngine = factory.kw["bind"]
    return factory(bind=engine.execution_options(**{SQLITE_READ_ONLY: True}), autoflush=False)
