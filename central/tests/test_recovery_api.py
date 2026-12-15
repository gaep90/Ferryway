"""Restore an existing installation: a first central writes its catalog copy to a local
destination, a new central (empty database) is rebuilt from it with the master key in the
setup wizard. Real restic; skipped without it (./dev py-test-restic)."""

import asyncio
import json
import logging
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import select
from sqlalchemy.engine import make_url

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Certificate, Node, User
from ferryway_central.db.models_alerts import Alert
from ferryway_central.recovery import copier, locations
from ferryway_central.recovery.restic import Restic
from ferryway_central.security import keys
from tests.agents import add_node, agent_client, channel, connect
from tests.conftest import PG_URL, _libpq
from tests.helpers import (
    Admin,
    Clock,
    complete_setup,
    install_clock,
    login,
    running,
    sc,
    session_of,
    step_up,
    wizard_admin,
    wizard_key,
)
from tests.recovery_fixtures import (
    RESTIC,
    local_access,
    needs_restic,
    provide_destinations,
    registry_reset,  # noqa: F401 - fixture
    restic_on_path,  # noqa: F401 - fixture
)

pytestmark = [needs_restic, pytest.mark.usefixtures("registry_reset", "restic_on_path")]

OTHER_KEY = "AAAQ-EAYE-AUDA-OCAJ-BIFQ-YDIO-B4IB-CEQT-CQKR-MFYY-DENB-WHA5-DYPQ"


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    path = tmp_path / "nas"
    path.mkdir()
    return path


def destination(path: Path, root: str = "ferryway") -> dict[str, Any]:
    return {"kind": "local", "params": {"path": str(path)}, "root": root}


class Original:
    """What the first central left behind."""

    admin: Admin
    node: Any
    ca_pem: str


def build_original(
    tmp_path: Path, database_url: str, dest: Path, c: Clock, caplog: pytest.LogCaptureFixture
) -> Original:
    settings = Settings(data_dir=tmp_path / "first", database_url=database_url)
    out = Original()
    with running(settings, caplog) as (client, code):
        out.admin = complete_setup(client, code, c)
        login(client, c, out.admin.username, out.admin.password, out.admin.secret)
        with agent_client(client) as agent:
            out.node = add_node(client, agent, c, out.admin)
        provide_destinations(local_access(dest))
        r = client.post("/api/v1/recovery/catalog/copy")
        assert r.status_code == 200, r.text
        assert [x["ok"] for x in r.json()["results"]] == [True]
        r = client.get("/api/v1/recovery/catalog")
        assert r.status_code == 200
        assert r.json()["state"]["targets"]["dest-1"]["ok"] is True
        out.ca_pem = (settings.agent_endpoint_dir / "ca.pem").read_text()
    locations.set_destinations_provider(None)
    return out


@pytest.fixture
def fresh(tmp_path: Path, database_url: str) -> Iterator[Callable[[str], Settings]]:
    """Settings of a second central with its own empty database: a SQLite file, or a new
    database on the test PostgreSQL server (dropped afterwards)."""
    created: list[str] = []

    def make(name: str) -> Settings:
        if not PG_URL:
            url = f"sqlite+aiosqlite:///{tmp_path / (name + '.sqlite')}"
        else:
            base = make_url(database_url)
            db = f"{base.database}_{name}"
            with psycopg.connect(_libpq(PG_URL), autocommit=True) as conn:
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
            created.append(db)
            url = base.set(database=db).render_as_string(hide_password=False)
        return Settings(data_dir=tmp_path / name, database_url=url)

    yield make
    if PG_URL:
        with psycopg.connect(_libpq(PG_URL), autocommit=True) as conn:
            for db in created:
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db))
                )


def inspect(client: TestClient, code: str | None, key: str, path: Path) -> Any:
    return client.post(
        "/api/v1/setup/restore/inspect",
        json={"master_key": key, "destination": destination(path)},
        headers=sc(code),
    )


def test_restore_an_existing_installation(
    tmp_path: Path,
    database_url: str,
    fresh: Callable[[str], Settings],
    dest: Path,
    c: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    original = build_original(tmp_path, database_url, dest, c, caplog)
    key = original.admin.master_key
    settings = fresh("second")
    responses: list[str] = []
    with running(settings, caplog) as (client, code):
        assert code is not None
        r = client.get("/api/v1/setup/restore/kinds")
        assert r.status_code == 200 and "local" in r.json()["kinds"]

        r = inspect(client, "WRONG-CODE", key, dest)
        assert r.status_code in (401, 403)
        r = inspect(client, code, "not-a-key", dest)
        assert (r.status_code, r.json()["code"]) == (422, "master_key_invalid")
        r = inspect(client, code, OTHER_KEY, dest)
        assert (r.status_code, r.json()["code"]) == (422, "master_key_wrong")
        r = inspect(client, code, key, tmp_path / "empty")
        assert (r.status_code, r.json()["code"]) == (404, "catalog_not_found")
        r = client.post(
            "/api/v1/setup/restore/inspect",
            json={"master_key": key, "destination": {"kind": "webdav", "params": {}}},
            headers=sc(code),
        )
        assert (r.status_code, r.json()["code"]) == (422, "kind_unsupported")
        # A stage 5 kind with missing settings is refused before restic runs.
        r = client.post(
            "/api/v1/setup/restore/inspect",
            json={"master_key": key, "destination": {"kind": "smb", "params": {}}},
            headers=sc(code),
        )
        assert (r.status_code, r.json()["code"]) == (422, "destination_invalid")
        # SFTP without a pinned host key would send the password to any server.
        r = client.post(
            "/api/v1/setup/restore/inspect",
            json={
                "master_key": key,
                "destination": {
                    "kind": "sftp",
                    "params": {"host": "192.0.2.50", "user": "backup"},
                    "secrets": {"password": "test-only-sftp-pass"},
                },
            },
            headers=sc(code),
        )
        assert (r.status_code, r.json()["code"]) == (422, "host_key_required")
        assert "test-only-sftp-pass" not in r.text

        r = inspect(client, code, key, dest)
        assert r.status_code == 200, r.text
        info = r.json()
        responses.append(r.text)
        assert info["compatible"] is True and info["reason"] is None
        assert info["counts"]["users"] == 1 and info["counts"]["nodes"] == 1
        assert info["versions"] == 1

        body = {"master_key": key, "destination": destination(dest), "snapshot_id": "0" * 64}
        r = client.post("/api/v1/setup/restore/apply", json=body, headers=sc(code))
        assert (r.status_code, r.json()["code"]) == (404, "snapshot_gone")

        body["snapshot_id"] = info["snapshot_id"]
        r = client.post("/api/v1/setup/restore/apply", json=body, headers=sc(code))
        assert r.status_code == 200, r.text
        responses.append(r.text)
        out = r.json()
        assert out["mode"] == "ready"
        assert out["report"]["catalog_snapshot"] == info["snapshot_id"]
        # Stage 5 provides the expected repositories (none in this catalog).
        assert out["report"]["catalog_checked"] is True

        assert client.get("/api/v1/setup/status").json()["mode"] == "ready"
        r = client.post("/api/v1/setup/restore/inspect", json={}, headers=sc(code))
        assert r.status_code in (401, 403, 409, 422)

        # The same users sign in with their own password and 2FA.
        login(client, c, original.admin.username, original.admin.password, original.admin.secret)
        r = client.get("/api/v1/recovery/report")
        assert r.status_code == 200 and r.json()["report"] == out["report"]
        with session_of(client) as db:
            assert [u.username for u in db(select(User))] == [original.admin.username]
            assert [str(n.id) for n in db(select(Node))] == [original.node.node_id]
            assert len(db(select(Certificate))) == 1
            actions = [e.action for e in db(select(AuditEntry))]
        assert "catalog.restore" in actions and "node.enroll" in actions

        # The CA came back: same agent-port trust file, and the node's certificate is accepted.
        assert (settings.agent_endpoint_dir / "ca.pem").read_text() == original.ca_pem
        with agent_client(client) as agent, channel(agent, original.node.fingerprint) as ws:
            welcome = connect(ws)
            assert welcome.node_id == original.node.node_id

        # Owner decision of 11 Dec: the rebuilt central is held, with a high alert, until an
        # administrator confirms that the old central is off.
        hold = client.get("/api/v1/recovery/hold").json()
        assert hold["held"] is True and hold["since"] and hold["catalog_created_at"]
        r = client.post("/api/v1/recovery/catalog/copy")
        assert (r.status_code, r.json()["code"]) == (409, "recovery_hold")
        with session_of(client) as db:
            held = db(select(Alert).where(Alert.event == "recovery_hold"))
        assert [(a.status, a.severity, a.occurrences) for a in held] == [("open", "high", 1)]

    key_file = settings.key_file
    assert keys.read_master_key_file(key_file) == keys.parse_master_key(key)
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    # A restart finds a completed installation, still held; the alert is not counted again.
    with running(settings, caplog) as (client, code):
        assert code is None
        login(client, c, original.admin.username, original.admin.password, original.admin.secret)
        assert client.get("/api/v1/recovery/hold").json()["held"] is True
        r = client.post("/api/v1/recovery/hold/confirm")
        assert r.status_code == 403 and r.headers["X-Ferryway-Step-Up"] == "required"
        r = client.post("/api/v1/recovery/hold/confirm", headers=step_up(c, original.admin.secret))
        assert r.status_code == 200 and r.json()["held"] is False
        assert client.get("/api/v1/recovery/hold").json() == {
            "held": False,
            "since": None,
            "catalog_created_at": None,
        }
        with session_of(client) as db:
            held = db(select(Alert).where(Alert.event == "recovery_hold"))
            released = db(select(AuditEntry).where(AuditEntry.action == "recovery.hold_release"))
        assert [(a.status, a.occurrences) for a in held] == [("closed", 1)]
        assert len(released) == 1 and released[0].actor_name == original.admin.username

    # No secret in the logs or answers.
    ks = keys.KeySet(keys.parse_master_key(key))
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (key, key.replace("-", ""), ks.catalog_password(), original.admin.password):
        assert secret not in logged
        for text in responses:
            assert secret not in text


def test_catalog_from_a_newer_schema_is_refused(
    fresh: Callable[[str], Settings], dest: Path, caplog: pytest.LogCaptureFixture
) -> None:
    master = keys.parse_master_key(OTHER_KEY)
    ks = keys.KeySet(master)
    body = {
        "format": "ferryway-catalog",
        "format_version": 1,
        "schema_revision": "s99_0001",
        "ferryway_version": "9.0.0",
        "created_at": "2026-12-10T10:00:00+00:00",
        "tables": [],
    }
    r = Restic(locations.catalog_location(local_access(dest)), ks.catalog_password(), binary=RESTIC)

    async def write() -> str:
        return await copier.write_catalog(r, json.dumps(body).encode(), "s99_0001")

    snapshot_id = asyncio.run(write())
    settings = fresh("third")
    with running(settings, caplog) as (client, code):
        r2 = inspect(client, code, OTHER_KEY, dest)
        assert r2.status_code == 200, r2.text
        assert (r2.json()["compatible"], r2.json()["reason"]) == (False, "catalog_too_new")
        r2 = client.post(
            "/api/v1/setup/restore/apply",
            json={
                "master_key": OTHER_KEY,
                "destination": destination(dest),
                "snapshot_id": snapshot_id,
            },
            headers=sc(code),
        )
        assert (r2.status_code, r2.json()["code"]) == (422, "catalog_too_new")
        assert client.get("/api/v1/setup/status").json()["mode"] == "setup"
    assert not settings.key_file.exists()


def test_restore_refused_when_the_wizard_made_another_key(
    tmp_path: Path,
    database_url: str,
    fresh: Callable[[str], Settings],
    dest: Path,
    c: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = build_original(tmp_path, database_url, dest, c, caplog)
    settings = fresh("fourth")
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        wizard_key(client, code)  # a new master key, different from the saved one
        info = inspect(client, code, original.admin.master_key, dest).json()
        r = client.post(
            "/api/v1/setup/restore/apply",
            json={
                "master_key": original.admin.master_key,
                "destination": destination(dest),
                "snapshot_id": info["snapshot_id"],
            },
            headers=sc(code),
        )
        assert (r.status_code, r.json()["code"]) == (409, "master_key_exists")
        assert client.get("/api/v1/setup/status").json()["mode"] == "setup"
        with session_of(client) as db:
            failures = [
                e.detail for e in db(select(AuditEntry).where(AuditEntry.action == "setup.restore"))
            ]
        assert failures == [{"reason": "master_key_exists"}]


def test_restore_answers_ready_when_a_later_step_fails(
    tmp_path: Path,
    database_url: str,
    fresh: Callable[[str], Settings],
    dest: Path,
    c: Clock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the database is rebuilt the setup code is dead: a failing CA read or audit write
    must not turn the answer into an error."""
    from ferryway_central.recovery import restore

    original = build_original(tmp_path, database_url, dest, c, caplog)
    settings = fresh("fifth")

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("simulated failure")

    with running(settings, caplog) as (client, code):
        info = inspect(client, code, original.admin.master_key, dest).json()
        monkeypatch.setattr(restore.pki, "load_ca", broken)
        monkeypatch.setattr(restore.audit, "record", broken)
        r = client.post(
            "/api/v1/setup/restore/apply",
            json={
                "master_key": original.admin.master_key,
                "destination": destination(dest),
                "snapshot_id": info["snapshot_id"],
            },
            headers=sc(code),
        )
        assert r.status_code == 200, r.text
        assert r.json()["mode"] == "ready" and r.json()["ca_fingerprint"] is None
        assert client.get("/api/v1/setup/status").json()["mode"] == "ready"
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "certificate authority cannot be read" in logged
    assert "could not be written to the audit log" in logged


def test_restore_starts_the_destinations_and_recovers_backups(
    tmp_path: Path,
    database_url: str,
    fresh: Callable[[str], Settings],
    dest: Path,
    c: Clock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setup mode starts no rclone (no keys) and recovers no backup: both run once the
    catalog is restored, or every data request gets a 502 and a restored pending backup keeps
    its node lock until the central restarts."""
    from ferryway_central.backup.service import BackupService
    from ferryway_central.destinations.supervisor import RcloneSupervisor

    original = build_original(tmp_path, database_url, dest, c, caplog)
    settings = fresh("sixth")
    seen: list[tuple[str, bool]] = []
    start, recover = RcloneSupervisor.start, BackupService.recover

    async def spy_start(self: RcloneSupervisor) -> None:
        seen.append(("rclone", self.runtime.keys is not None))
        await start(self)

    async def spy_recover(self: BackupService) -> None:
        seen.append(("backups", self.runtime.keys is not None))
        await recover(self)

    from ferryway_central.restores.service import RestoreService

    closed: list[bool] = []
    close_inherited = RestoreService.close_inherited

    async def spy_close(self: RestoreService) -> int:
        closed.append(self.runtime.keys is not None)
        return await close_inherited(self)

    monkeypatch.setattr(RcloneSupervisor, "start", spy_start)
    monkeypatch.setattr(BackupService, "recover", spy_recover)
    monkeypatch.setattr(RestoreService, "close_inherited", spy_close)
    with running(settings, caplog) as (client, code):
        assert seen == [("rclone", False), ("backups", False)]  # setup mode: nothing to do
        info = inspect(client, code, original.admin.master_key, dest).json()
        r = client.post(
            "/api/v1/setup/restore/apply",
            json={
                "master_key": original.admin.master_key,
                "destination": destination(dest),
                "snapshot_id": info["snapshot_id"],
            },
            headers=sc(code),
        )
        assert r.status_code == 200, r.text
        assert seen[2:] == [("rclone", True), ("backups", True)]
        # Stage 11: the restores open in the catalog are closed right after the restore.
        assert closed and closed[-1] is True
        assert "could not close the restored open" not in caplog.text
