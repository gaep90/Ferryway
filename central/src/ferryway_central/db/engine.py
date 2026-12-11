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

Statement parameters are never put into exception messages (``hide_parameters``): they can be
password hashes, encrypted secrets or token hashes, and errors end up in logs.
"""

from typing import Any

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


def _sqlite_on_begin(conn: Connection) -> None:
    if conn.get_execution_options().get(SQLITE_READ_ONLY):
        conn.exec_driver_sql("BEGIN DEFERRED")
    else:
        conn.exec_driver_sql("BEGIN IMMEDIATE")


def create_engine(url: str, **kwargs: Any) -> AsyncEngine:
    """Create the async engine for ``url`` with the per-dialect connection setup."""
    kwargs.setdefault("hide_parameters", True)
    engine = create_async_engine(url, pool_pre_ping=not is_sqlite(url), **kwargs)
    if is_sqlite(url):
        event.listen(engine.sync_engine, "connect", _sqlite_on_connect)
        event.listen(engine.sync_engine, "begin", _sqlite_on_begin)
    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory; objects stay usable after commit (``expire_on_commit=False``)."""
    return async_sessionmaker(engine, expire_on_commit=False)
