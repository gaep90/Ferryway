"""Async engine and session factory (SQLAlchemy 2, ``aiosqlite`` or ``psycopg``).

SQLite connections get ``journal_mode=WAL``, ``foreign_keys=ON``, ``secure_delete=ON`` and a
busy timeout. The pysqlite implicit transaction handling is replaced by an explicit
``BEGIN IMMEDIATE`` so DDL in migrations is transactional and SAVEPOINT works, as recommended in
https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#serializable-isolation-savepoints-transactional-ddl
``IMMEDIATE`` takes the write lock when the transaction starts: transactions that read and then
write are serialised (waiting up to the busy timeout) instead of failing with
``SQLITE_BUSY_SNAPSHOT`` when another connection committed in between. Keep slow work (password
hashing) outside transactions. A long read-only transaction (the catalog export) asks for a
deferred ``BEGIN`` with the execution option :data:`SQLITE_READ_ONLY` instead: in WAL mode it
reads one consistent snapshot without holding the write lock
(https://www.sqlite.org/isolation.html, https://www.sqlite.org/wal.html#concurrency).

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

Statement parameters are never put into exception messages (``hide_parameters``): they can be
password hashes, encrypted secrets or token hashes, and errors end up in logs.
"""

import asyncio
from collections.abc import Awaitable
from typing import Any

import aiosqlite
from sqlalchemy import event
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry

SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_READ_ONLY = "ferryway_sqlite_read_only"
"""Execution option: begin the transaction with a deferred ``BEGIN`` (reads only)."""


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


def _sqlite_on_begin(conn: Connection) -> None:
    if conn.get_execution_options().get(SQLITE_READ_ONLY):
        conn.exec_driver_sql("BEGIN DEFERRED")
    else:
        conn.exec_driver_sql("BEGIN IMMEDIATE")


def create_engine(url: str, **kwargs: Any) -> AsyncEngine:
    """Create the async engine for ``url`` with the per-dialect connection setup."""
    kwargs.setdefault("hide_parameters", True)
    if is_sqlite(url):
        connect_args = {"async_creator_fn": _sqlite_connect, **kwargs.get("connect_args", {})}
        kwargs["connect_args"] = connect_args
    engine = create_async_engine(url, pool_pre_ping=not is_sqlite(url), **kwargs)
    if is_sqlite(url):
        event.listen(engine.sync_engine, "connect", _sqlite_on_connect)
        event.listen(engine.sync_engine, "begin", _sqlite_on_begin)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory; objects stay usable after commit (``expire_on_commit=False``)."""
    return async_sessionmaker(engine, expire_on_commit=False)
