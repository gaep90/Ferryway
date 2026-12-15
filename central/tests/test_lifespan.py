"""Startup sequence: lease check -> migrate -> master key or setup mode -> lease -> purge;
shutdown releases. Database file modes, web interface."""

import asyncio
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from ferryway_central import app as app_module
from ferryway_central import settings_store
from ferryway_central.app import StartupError, create_app
from ferryway_central.backup.service import BackupService
from ferryway_central.clock import utcnow
from ferryway_central.config import Settings
from ferryway_central.db.engine import create_engine, create_session_factory
from ferryway_central.db.models import InstanceLease
from ferryway_central.instance import InstanceAlreadyRunningError
from ferryway_central.runtime import Runtime
from ferryway_central.security import keys


@pytest.fixture
def settings(tmp_path: Path, database_url: str) -> Settings:
    return Settings(data_dir=tmp_path / "data", database_url=database_url)


def _never() -> None:
    raise AssertionError("lease lost")


def test_setup_mode_without_key(settings: Settings) -> None:
    app = create_app(settings, on_lease_lost=_never)
    with TestClient(app) as client:
        runtime: Runtime = app.state.runtime
        assert runtime.keys is None
        assert client.get("/healthz").status_code == 200
        holder = runtime.lease.holder
    assert asyncio.run(_lease_holder(settings)) is None
    assert holder is not None


def test_loads_existing_key(settings: Settings) -> None:
    master = bytes(range(32))
    keys.write_master_key_file(settings.key_file, master)
    app = create_app(settings, on_lease_lost=_never)
    with TestClient(app):
        runtime: Runtime = app.state.runtime
        assert runtime.keys is not None
        assert runtime.keys.master == master


def test_insecure_key_file_refused(settings: Settings) -> None:
    keys.write_master_key_file(settings.key_file, bytes(32))
    settings.key_file.chmod(0o644)
    with pytest.raises(keys.InsecureKeyFileError), TestClient(create_app(settings)):
        pass


def test_missing_key_after_setup_is_fatal(settings: Settings) -> None:
    with TestClient(create_app(settings, on_lease_lost=_never)):
        pass
    asyncio.run(_mark_setup_completed(settings))
    with pytest.raises(StartupError, match="missing"), TestClient(create_app(settings)):
        pass


def test_second_instance_refused(settings: Settings) -> None:
    with (
        TestClient(create_app(settings, on_lease_lost=_never)),
        pytest.raises(InstanceAlreadyRunningError),
        TestClient(create_app(settings)),
    ):
        pass
    with TestClient(create_app(settings, on_lease_lost=_never)):
        pass


async def _lease_holder(settings: Settings) -> object:
    engine = create_engine(settings.database_url)
    try:
        async with create_session_factory(engine)() as s:
            row = await s.get(InstanceLease, 1)
            return None if row is None else row.holder
    finally:
        await engine.dispose()


async def _mark_setup_completed(settings: Settings) -> None:
    engine = create_engine(settings.database_url)
    try:
        async with create_session_factory(engine).begin() as s:
            await settings_store.set_value(s, settings_store.SETUP_COMPLETED, True)
    finally:
        await engine.dispose()


def test_sqlite_files_private(settings: Settings, tmp_path: Path) -> None:
    if not settings.database_url.startswith("sqlite"):
        pytest.skip("SQLite only")
    settings.data_dir.mkdir(mode=0o755)  # an existing volume or bind mount
    with TestClient(create_app(settings, on_lease_lost=_never)):
        db_file = Path(str(make_url(settings.database_url).database))
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600
        wal = db_file.with_name(db_file.name + "-wal")
        assert wal.exists() and stat.S_IMODE(wal.stat().st_mode) == 0o600
    db_file.chmod(0o644)
    with TestClient(create_app(settings, on_lease_lost=_never)):
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600


def test_second_instance_refused_before_migrating(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TestClient(create_app(settings, on_lease_lost=_never)):

        async def no_migration(*_args: object) -> None:
            raise AssertionError("migrated under a running instance")

        monkeypatch.setattr(app_module, "upgrade_to_head", no_migration)
        with pytest.raises(InstanceAlreadyRunningError), TestClient(create_app(settings)):
            pass


def test_serves_the_web_interface(settings: Settings, tmp_path: Path) -> None:
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>index-example</title>")
    (web / "assets" / "app-example.js").write_text("console.log('asset-example');")
    (tmp_path / "outside.txt").write_text("outside-example")
    settings = settings.model_copy(update={"web_dir": web})
    with TestClient(create_app(settings, on_lease_lost=_never)) as client:
        for path in ("/", "/users", "/audit?x=1"):
            r = client.get(path)
            assert r.status_code == 200 and "index-example" in r.text, path
            assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        r = client.get("/assets/app-example.js")
        assert r.status_code == 200 and "asset-example" in r.text
        assert "outside-example" not in client.get("/../outside.txt").text
        assert "outside-example" not in client.get("/%2e%2e/outside.txt").text
        r = client.get("/api/v1/nothing-here")
        assert r.status_code == 404 and r.headers["content-type"] == "application/json"
        assert client.get("/api/v1/version").status_code == 200


def test_missing_web_interface_is_fatal(settings: Settings, tmp_path: Path) -> None:
    with pytest.raises(StartupError, match="web interface"):
        create_app(settings.model_copy(update={"web_dir": tmp_path / "missing"}))


def test_sweep_after_backup_close_starts_nothing(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At shutdown the backup sweep loop is cancelled only after the backup service is closed.
    A sweep due in between started a metadata round that nothing waited for: it could still
    hold a database connection when the engine was disposed, and that connection, returned to
    the disposed pool, stayed open (a ResourceWarning in a later test on PostgreSQL)."""
    close, meta_round = BackupService.close, BackupService._meta_round
    started: list[str] = []

    async def close_then_sweep(self: BackupService) -> None:
        await close(self)
        started.clear()  # a round of the real loop before the body ran does not count
        self._last_meta_retry = None  # the sweep due now starts a metadata round
        await self.sweep()

    async def spy(self: BackupService) -> None:
        started.append("metadata round")
        await meta_round(self)

    monkeypatch.setattr(BackupService, "close", close_then_sweep)
    monkeypatch.setattr(BackupService, "_meta_round", spy)
    with TestClient(create_app(settings, on_lease_lost=_never)) as client:
        runtime: Runtime = client.app.state.runtime  # type: ignore[attr-defined]
        assert runtime.backups is not None
        runtime.backups._last_meta_retry = utcnow()  # no round of its own while running
    assert started == []
    assert runtime.backups._tasks == set()
