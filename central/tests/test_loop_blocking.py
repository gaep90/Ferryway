"""The event loop and the write lock are not held by work that can be done without them (the
stall under load, December 2026). Checked by what runs where, never by elapsed time."""

import asyncio
import gc
import os
import threading
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text

from ferryway_central.__main__ import prepare
from ferryway_central.app import create_app
from ferryway_central.auth import sessions
from ferryway_central.config import Settings
from ferryway_central.db.engine import is_sqlite
from ferryway_central.db.models import UserSession
from ferryway_central.schedule.times import known_zones
from ferryway_central.security import keys
from ferryway_central.setup import wizard
from tests.helpers import complete_setup, install_clock, login, running, session_of


@pytest.fixture
def settings(tmp_path: Path, database_url: str) -> Settings:
    return Settings(data_dir=tmp_path / "data", database_url=database_url)


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_key_files_are_synced_off_the_loop(
    settings: Settings, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = install_clock(monkeypatch)
    calls: list[bool] = []
    fsync = os.fsync

    def recorded(fd: int) -> None:
        calls.append(_on_loop())
        fsync(fd)

    monkeypatch.setattr(os, "fsync", recorded)
    with running(settings, caplog) as (client, code):
        complete_setup(client, code, c)
    assert len(calls) >= 4  # setup key and master key: file and directory each
    assert not any(calls), "fsync on the event loop"


@pytest.mark.parametrize("cancels", [1, 2])
async def test_a_cancelled_master_key_write_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancels: int
) -> None:
    """The state that goes with the file is not saved: a file left behind would make the next
    try answer that a master key already exists. A second cancellation (an outer scope repeats
    it) changes nothing."""
    path = tmp_path / "master.key"
    started, go, ended = threading.Event(), threading.Event(), threading.Event()
    write = keys.write_master_key_file

    def slow(target: Path, key: bytes) -> None:
        started.set()
        go.wait(10)
        write(target, key)

    unlink = Path.unlink

    def removed(self: Path, missing_ok: bool = False) -> None:
        unlink(self, missing_ok=missing_ok)
        if self == path:
            ended.set()

    monkeypatch.setattr(keys, "write_master_key_file", slow)
    monkeypatch.setattr(Path, "unlink", removed)
    task = asyncio.ensure_future(wizard._write_key_file(path, keys.generate_master_key()))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
    finally:
        go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(ended.wait, 10), "the written file was not removed"
    assert not path.exists()


def test_time_zone_check_reads_the_zone_files_once(monkeypatch: pytest.MonkeyPatch) -> None:
    known_zones()

    def refused() -> set[str]:
        raise AssertionError("the zone files were read again")

    monkeypatch.setattr("zoneinfo.available_timezones", refused)
    assert wizard.check_timezone("Europe/Rome") == "Europe/Rome"
    with pytest.raises(wizard.WizardError):
        wizard.check_timezone("Europe/Nowhere")


def test_get_requests_do_not_wait_for_a_writer(
    settings: Settings, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GET answers while a write transaction is open, and records the use of its session at
    most once a minute."""
    c = install_clock(monkeypatch)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, admin.username, admin.password, admin.secret)
        runtime = client.app.state.runtime  # type: ignore[attr-defined]
        portal = client.portal
        assert portal is not None
        updates: list[str] = []

        def seen(_c: object, _cu: object, statement: str, *_args: object) -> None:
            if statement.startswith("UPDATE sessions"):
                updates.append(statement)

        event.listen(runtime.engine.sync_engine, "before_cursor_execute", seen)
        if is_sqlite(settings.database_url):
            writer = runtime.session_factory()
            portal.call(writer.execute, text("SELECT 1"))  # BEGIN IMMEDIATE: the write lock
            try:
                for path in ("auth/me", "stacks", "operations", "nodes", "overview", "migrations"):
                    assert client.get(f"/api/v1/{path}").status_code == 200, path
                # Read through the migration service, not the request's session: nothing found.
                for path in (f"migrations/{uuid4()}", f"migrations/targets?stack_id={uuid4()}"):
                    assert client.get(f"/api/v1/{path}").status_code == 404, path
            finally:
                portal.call(writer.close)
        assert client.get("/api/v1/auth/me").status_code == 200
        assert updates == []
        c.now += sessions.TOUCH_EVERY
        for _ in range(3):
            assert client.get("/api/v1/auth/me").status_code == 200
        assert len(updates) == 1
        with session_of(client) as rows:
            assert c.now in [s.last_used_at for s in rows(select(UserSession))]
        c.now += UserSession.IDLE_TIMEOUT - timedelta(seconds=1)
        assert client.get("/api/v1/auth/me").status_code == 200


def test_idle_sweeps_do_not_take_the_write_lock(
    settings: Settings, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks that run every few seconds read first: with nothing to do they neither wait
    for a writer nor hold the write lock."""
    if not is_sqlite(settings.database_url):
        pytest.skip("SQLite's write lock")
    c = install_clock(monkeypatch)
    with running(settings, caplog) as (client, code):
        complete_setup(client, code, c)
        runtime = client.app.state.runtime  # type: ignore[attr-defined]
        portal = client.portal
        assert portal is not None
        notifier = client.app.state.notifier  # type: ignore[attr-defined]
        # The hourly purges are not idle.
        for service in (runtime.backups, runtime.restores, runtime.migrations, notifier):
            service._last_purge = c.now
        notifier._last_check = None  # the checks of every minute run too
        writer = runtime.session_factory()
        portal.call(writer.execute, text("SELECT 1"))  # BEGIN IMMEDIATE: the write lock
        try:
            portal.call(runtime.ops.sweep, c.now)
            portal.call(runtime.backups.sweep, c.now)
            portal.call(runtime.restores.sweep, c.now)
            portal.call(runtime.migrations.sweep, c.now)
            portal.call(runtime.schedules.engine.advance_all, c.now)
            portal.call(notifier.tick, c.now)
            # After every child without a parent (a check of a plan, "start anyway").
            portal.call(runtime.restores._after_remnant_stop, uuid4())
        finally:
            portal.call(writer.close)


def test_startup_resolves_the_routes_and_freezes_the_heap(settings: Settings) -> None:
    app = create_app(settings)
    before = gc.get_freeze_count()
    try:
        known_zones.cache_clear()
        prepare(app)
        assert known_zones.cache_info().currsize == 1
        assert gc.get_freeze_count() > before
        included = [r for r in app.router.routes if hasattr(r, "effective_candidates")]
        assert included and all(r._effective_candidates for r in included)
    finally:
        # This application must not outlive the test (the frozen heap is never collected).
        gc.unfreeze()
        del app, included
        gc.collect()
        gc.freeze()
