"""Shared fixtures. Database tests run on SQLite by default, or on PostgreSQL when
``FERRYWAY_TEST_DATABASE_URL`` is set (``./dev py-test-pg``): each test gets a fresh database."""

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
from argon2 import PasswordHasher
from psycopg import sql
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.db.engine import create_engine, create_session_factory
from ferryway_central.db.migrate import run_command
from ferryway_central.portainer import sync
from ferryway_central.security import passwords

PG_URL = os.environ.get("FERRYWAY_TEST_DATABASE_URL")
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def cheap_password_hashing() -> Iterator[None]:
    """Argon2id with minimal cost: the same code paths, fast tests."""
    previous = passwords.set_hasher(PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    yield
    passwords.set_hasher(previous)


@pytest.fixture(autouse=True)
def immediate_portainer_triggers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Triggered Portainer matching starts at once instead of after the coalescing delay, so
    :func:`tests.helpers.settle` can wait for it before results are checked."""
    monkeypatch.setattr(sync, "TRIGGER_DELAY", timedelta(0))


def _libpq(url: str) -> str:
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


@pytest.fixture
def database_url(tmp_path: Path) -> Iterator[str]:
    if not PG_URL:
        yield f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite'}"
        return
    name = f"t_{uuid.uuid4().hex[:20]}"
    with psycopg.connect(_libpq(PG_URL), autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with psycopg.connect(_libpq(PG_URL), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_engine(database_url)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture
async def migrated(engine: AsyncEngine) -> AsyncEngine:
    await run_command(engine, "upgrade", "head")
    return engine


@pytest.fixture
def session_factory(migrated: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(migrated)


@pytest.fixture
async def session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with session_factory() as s:
        yield s
