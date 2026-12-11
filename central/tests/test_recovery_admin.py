"""Admin recovery API without restic: roles on the four /recovery routes, and the routes with
no destination configured."""

from pathlib import Path

import pytest
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry
from tests.helpers import (
    CSRF,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    session_of,
    step_up,
)

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value

ROUTES = [
    ("GET", "/api/v1/recovery/catalog"),
    ("POST", "/api/v1/recovery/catalog/copy"),
    ("GET", "/api/v1/recovery/report"),
    ("POST", "/api/v1/recovery/compare"),
]


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


def test_admin_endpoints_need_an_admin(
    tmp_path: Path, database_url: str, c: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(data_dir=tmp_path / "solo", database_url=database_url)
    with running(settings, caplog) as (client, code):
        assert client.get("/api/v1/recovery/report").status_code == 503
        admin = complete_setup(client, code, c)
        for method, url in ROUTES:
            assert client.request(method, url).status_code == 401, url
        login(client, c, admin.username, admin.password, admin.secret)
        assert client.get("/api/v1/recovery/report").json() == {"report": None}
        r = client.get("/api/v1/recovery/catalog")
        assert r.status_code == 200 and r.json()["state"] == {} and r.json()["keep"] == 30
        r = client.post("/api/v1/recovery/catalog/copy")
        assert r.status_code == 200 and r.json() == {"results": []}  # no destination yet
        r = client.post("/api/v1/recovery/catalog/copy", json={"recreate": "dest-1"})
        assert r.status_code == 200 and r.json() == {"results": []}
        r = client.post("/api/v1/recovery/catalog/copy", json={"other": 1})
        assert r.status_code == 422
        r = client.post("/api/v1/recovery/compare")
        assert r.status_code == 200
        assert r.json()["report"]["destinations"] == []

        # An observer is refused on every route, and each refusal is audited.
        r = client.post(
            "/api/v1/users",
            json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 201, r.text
        with other_client(client, headers=dict(CSRF)) as obs:
            enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
            assert obs.get("/api/v1/auth/me").status_code == 200
            for method, url in ROUTES:
                r = obs.request(method, url)
                assert r.status_code == 403, url
                assert "admin role" in r.json()["detail"]
        with session_of(client) as db:
            denied = db(
                select(AuditEntry).where(
                    AuditEntry.action == "auth.forbidden", AuditEntry.actor_name == OBSERVER
                )
            )
            requests = db(select(AuditEntry).where(AuditEntry.action == "catalog.copy_request"))
        assert {e.detail["path"] for e in denied if e.detail} == {u for _m, u in ROUTES}
        assert len(requests) == 2  # only the admin's
