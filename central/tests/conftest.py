"""Shared fixtures. Database tests run on SQLite by default, or on PostgreSQL when
``FERRYWAY_TEST_DATABASE_URL`` is set (``./dev py-test-pg``): each test gets a fresh database."""

import gc
import os
import resource
import sys
import time
import uuid
from collections.abc import AsyncIterator, Generator, Iterator
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
from argon2 import PasswordHasher
from fastapi import FastAPI
from psycopg import sql
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.db.engine import create_engine, create_session_factory
from ferryway_central.db.migrate import run_command
from ferryway_central.db.models import Base
from ferryway_central.portainer import sync
from ferryway_central.security import passwords

PG_URL = os.environ.get("FERRYWAY_TEST_DATABASE_URL")
REPO_ROOT = Path(__file__).resolve().parents[2]
# "gw<n>" in a parallel run (pytest-xdist, ./dev runs FW_TEST_WORKERS processes), else "main".
WORKER = os.environ.get("PYTEST_XDIST_WORKER", "main")


class GcProbe:
    """Probe for the stall under load (STATUS.md, 22 Dec): with ``FW_TEST_GC_PROBE=<file>``
    (relative to the repository root) every full (generation 2) collection longer than
    :attr:`LIMIT` seconds is appended to that file with the test it happened in and the heap
    size; every :attr:`EVERY` tests a heap line is added too. Off by default; never a warning
    (warnings fail the tests)."""

    LIMIT = 1.0
    EVERY = 100

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.started = 0.0
        self.pauses: list[float] = []
        self.longest = 0.0
        self.tests = 0
        gc.callbacks.append(self.callback)

    def callback(self, phase: str, info: dict[str, int]) -> None:
        if info["generation"] != 2:
            return
        if phase == "start":
            self.started = time.perf_counter()
            return
        pause = time.perf_counter() - self.started
        self.longest = max(self.longest, pause)
        if pause > self.LIMIT:
            self.pauses.append(pause)

    def after(self, nodeid: str) -> None:
        self.tests += 1
        if not self.pauses and self.tests % self.EVERY:
            return
        pauses = " ".join(f"{p:.2f}s" for p in self.pauses) or "-"
        line = (
            f"{time.strftime('%H:%M:%S')} {WORKER} test={self.tests} {nodeid} "
            f"gen2_pauses_over_1s={pauses} longest_gen2={self.longest:.3f}s "
            f"objects={len(gc.get_objects())} frozen={gc.get_freeze_count()} maxrss_kb="
            f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}\n"
        )
        self.pauses.clear()
        with self.path.open("a") as f:
            f.write(line)


_gc_probe_file = os.environ.get("FW_TEST_GC_PROBE")
GC_PROBE = GcProbe(REPO_ROOT / _gc_probe_file) if _gc_probe_file else None


USED_DATABASE: list[bool] = []


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, object, object]:
    if GC_PROBE is not None:
        GC_PROBE.pauses.clear()
    try:
        return (yield)
    finally:
        if USED_DATABASE:  # only now pytest has let go of the test's fixtures
            USED_DATABASE.clear()
            gc.collect()
        if GC_PROBE is not None:
            GC_PROBE.after(item.nodeid)


DIALECT_QUERIES = [q for q in vars(PGDialect).values() if hasattr(q, "cache_clear")]


def pytest_collection_finish(session: pytest.Session) -> None:
    """The modules and collected tests (about 300,000 objects) stay until the process ends:
    full collections skip them from here on (:func:`gc.freeze`), or each would pause every
    thread, the event loop's too, for a large part of a second on a loaded machine."""
    gc.collect()
    gc.freeze()


LAST_TEST = [""]


def _applications() -> int:
    return sum(type(o) is FastAPI for o in gc.get_objects())


@pytest.fixture(autouse=True)
def no_application_left(request: pytest.FixtureRequest) -> Iterator[None]:
    """The test before this one let go of its application.

    One application is about 60,000 objects. A list that kept them all (24 Dec) made the full
    collections of a worker stop the process for seconds, and waits of 5 s in unrelated tests ran
    out. The applications found are frozen, so each is reported once; after a failed test pytest
    itself holds its frames (``sys.last_value``), nothing is checked then."""
    before, LAST_TEST[0] = LAST_TEST[0], request.node.nodeid
    if getattr(sys, "last_value", None) is None:
        left = _applications()
        if left:  # perhaps only not collected yet: a test without a database
            gc.collect()
            left = _applications()
        if left:
            gc.freeze()
        assert not left, f"{left} applications still in memory after {before}"
    yield


@pytest.fixture(autouse=True)
def forget_compiled_statements() -> Iterator[None]:
    """Drop what the test's engine left in the process-wide mappers.

    SQLAlchemy keeps the INSERT, UPDATE and DELETE statements it compiles for a mapped class on
    the class's mapper, keyed by the engine's dialect instance (``Mapper._compiled_cache``, up
    to 150 per class). The central has one engine for its whole life, so the cache is small
    there; here every test makes an engine and each entry would keep its dialect, compiled
    statements and identifiers alive: about 3,700 objects per test, over a million in a worker,
    and full collections that stop the process for seconds. The application of the test (about
    60,000 objects in cycles) is collected right after (:func:`pytest_runtest_protocol`), between
    tests and not in a later wait.

    The PostgreSQL dialect keeps the catalog queries of the migrations' reflection in the same
    way (``functools.lru_cache`` on its methods, 128 entries keyed by the dialect instance):
    about 4,400 objects per test, up to half a million."""
    yield
    used = False
    for mapper in Base.registry.mappers:
        cache = mapper.__dict__.get("_compiled_cache")
        if cache:
            used = True
            cache.clear()
    if used:
        if PG_URL:
            for query in DIALECT_QUERIES:
                query.cache_clear()
        USED_DATABASE.append(True)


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
    name = f"t_{WORKER}_{uuid.uuid4().hex[:20]}"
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
