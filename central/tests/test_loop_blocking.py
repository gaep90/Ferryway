"""The event loop and the write lock are not held by work that can be done without them (the
stall under load, December 2026). Checked by what runs where, never by elapsed time."""

import asyncio
import gc
import os
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select, text

from ferryway_central.__main__ import prepare
from ferryway_central.app import create_app
from ferryway_central.auth import sessions
from ferryway_central.config import Settings
from ferryway_central.db.engine import is_sqlite
from ferryway_central.db.models import UserSession
from ferryway_central.schedule.times import known_zones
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
                for path in ("auth/me", "stacks", "operations", "nodes", "overview"):
                    assert client.get(f"/api/v1/{path}").status_code == 200, path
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
        for service in (runtime.backups, runtime.restores):  # the hourly purges are not idle
            service._last_purge = c.now
        writer = runtime.session_factory()
        portal.call(writer.execute, text("SELECT 1"))  # BEGIN IMMEDIATE: the write lock
        try:
            portal.call(runtime.ops.sweep, c.now)
            portal.call(runtime.backups.sweep, c.now)
            portal.call(runtime.restores.sweep, c.now)
            portal.call(runtime.schedules.engine.advance_all, c.now)
            portal.call(client.app.state.notifier.deliver_due, c.now)  # type: ignore[attr-defined]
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
