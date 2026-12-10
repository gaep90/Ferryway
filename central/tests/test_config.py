from pathlib import Path

import pytest

from ferryway_central.config import Settings


def test_defaults_follow_data_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FERRYWAY_DATA_DIR", "/srv/ferryway-example")
    s = Settings()
    assert s.database_url == "sqlite+aiosqlite:////srv/ferryway-example/ferryway.sqlite"
    assert s.key_file == Path("/srv/ferryway-example/master.key")
    assert s.backup_dir == Path("/srv/ferryway-example/backups")
    assert s.cookie_secure is True
    assert s.listen_port == 8080


def test_plain_driver_names_are_mapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FERRYWAY_DATABASE_URL", "postgresql://u:p@db.example.test/ferryway")
    s = Settings()
    assert s.database_url.startswith("postgresql+psycopg://")
    assert "u:p@" not in repr(s)
    monkeypatch.setenv("FERRYWAY_DATABASE_URL", "sqlite:////tmp/x.sqlite")
    assert Settings().database_url == "sqlite+aiosqlite:////tmp/x.sqlite"


def test_explicit_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FERRYWAY_MASTER_KEY_FILE", "/run/secrets/key")
    monkeypatch.setenv("FERRYWAY_COOKIE_SECURE", "false")
    monkeypatch.setenv("FERRYWAY_TEST_DATABASE_URL", "ignored")
    s = Settings()
    assert s.key_file == Path("/run/secrets/key")
    assert s.cookie_secure is False
