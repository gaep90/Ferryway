"""Users and audit API: roles, step-up, last admin, 2FA reset, audit filters and export."""

import csv
import inspect
import io
import json
import typing
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central.api import audit as audit_api
from ferryway_central.api import auth as auth_api
from ferryway_central.api import setup as setup_api
from ferryway_central.api import users as users_api
from ferryway_central.auth.deps import STEP_UP_HEADER, StepUpCode, require_step_up
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    GLOBALS,
    Admin,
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


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, Admin]]:
    """Running app with the admin logged in."""
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield client, admin


def create(client: TestClient, c: Clock, admin: Admin, username: str, role: str) -> str:
    r = client.post(
        "/api/v1/users",
        json={"username": username, "password": OBSERVER_PASSWORD, "role": role},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def test_observer_denied_on_admin_endpoints(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    create(client, c, admin, OBSERVER, "observer")
    with other_client(client, headers=dict(CSRF)) as obs:
        secret, _codes = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        users = obs.get("/api/v1/users")
        assert users.status_code == 200  # read-only listing is allowed
        admin_id = next(u["id"] for u in users.json() if u["username"] == ADMIN_NAME)
        # A valid step-up code must not be spent: the role check comes first.
        c.next_step()
        header = {STEP_UP_HEADER: c.code(secret)}
        calls = [
            (
                "POST",
                "/api/v1/users",
                {"username": "x-example", "password": OBSERVER_PASSWORD, "role": "admin"},
            ),
            ("PATCH", f"/api/v1/users/{admin_id}", {"disabled": True}),
            ("POST", f"/api/v1/users/{admin_id}/reset-2fa", None),
            ("GET", "/api/v1/audit", None),
            ("GET", "/api/v1/audit/export", None),
        ]
        for method, url, body in calls:
            r = obs.request(method, url, json=body, headers=header)
            assert r.status_code == 403, url
            assert "admin role" in r.json()["detail"]
        # Every refusal is in the audit log (denied).
        with session_of(client) as db:
            denied = db(
                select(AuditEntry).where(
                    AuditEntry.action == "auth.forbidden", AuditEntry.outcome == "denied"
                )
            )
        assert len(denied) == len(calls)
        assert all(e.actor_name == OBSERVER for e in denied)
        assert {e.detail["path"] for e in denied if e.detail} >= {"/api/v1/users", "/api/v1/audit"}
        # The code is still unused: the observer's own step-up accepts it.
        r = obs.post(
            "/api/v1/auth/me/password",
            json={"current": OBSERVER_PASSWORD, "new": OBSERVER_PASSWORD + "x"},
            headers=header,
        )
        assert r.status_code == 204


def test_step_up_required_and_replay_protected(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    body = {"username": "new-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    r = client.post("/api/v1/users", json=body)
    assert r.status_code == 403
    assert r.headers["x-ferryway-step-up"] == "required"
    r = client.post("/api/v1/users", json=body, headers={STEP_UP_HEADER: "000000"})
    assert r.status_code == 403
    header = step_up(c, admin.secret)
    r = client.post("/api/v1/users", json=body, headers=header)
    assert r.status_code == 201
    user_id = r.json()["id"]
    # The same code again (same step): replay.
    r = client.patch(f"/api/v1/users/{user_id}", json={"role": "admin"}, headers=header)
    assert r.status_code == 403
    assert r.headers["x-ferryway-step-up"] == "required"
    r = client.patch(
        f"/api/v1/users/{user_id}", json={"role": "admin"}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 200 and r.json()["role"] == "admin"
    entries = client.get("/api/v1/audit", params={"action": "auth.step_up"}).json()["items"]
    assert sorted(e["outcome"] for e in entries) == ["denied", "failure", "failure"]
    denied = next(e for e in entries if e["outcome"] == "denied")
    assert denied["detail"] == {"path": "/api/v1/users", "method": "POST", "reason": "missing"}


def test_step_up_failures_lock(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    body = {"username": "new-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    good = c.code(admin.secret)
    bad = "000000" if good != "000000" else "111111"
    for _ in range(5):
        r = client.post("/api/v1/users", json=body, headers={STEP_UP_HEADER: bad})
        assert r.status_code == 403
    r = client.post("/api/v1/users", json=body, headers=step_up(c, admin.secret))
    assert r.status_code == 403
    assert "5 minutes" in r.json()["detail"]
    assert r.json()["code"] == "account_locked"
    c.advance(minutes=5)
    r = client.post("/api/v1/users", json=body, headers=step_up(c, admin.secret))
    assert r.status_code == 201


def test_create_user_validation(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    create(client, c, admin, OBSERVER, "observer")
    r = client.post(
        "/api/v1/users",
        json={"username": OBSERVER.upper(), "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 409
    r = client.post(
        "/api/v1/users",
        json={"username": "short-example", "password": "too-short", "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 422
    assert "too-short" not in r.text
    r = client.post(
        "/api/v1/users",
        json={"username": "x-example", "password": OBSERVER_PASSWORD, "role": "root"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 422
    assert OBSERVER_PASSWORD not in r.text  # validation errors never echo input


def test_last_admin_protected(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    me = client.get("/api/v1/auth/me").json()["id"]
    for change in ({"role": "observer"}, {"disabled": True}):
        r = client.patch(f"/api/v1/users/{me}", json=change, headers=step_up(c, admin.secret))
        assert r.status_code == 409, change
    assert client.get("/api/v1/auth/me").json()["role"] == "admin"
    other = create(client, c, admin, "second-admin", "admin")
    r = client.patch(
        f"/api/v1/users/{me}", json={"role": "observer"}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 200
    # Now an observer: admin endpoints refuse.
    r = client.patch(
        f"/api/v1/users/{other}", json={"disabled": True}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 403


def test_disable_user_closes_sessions(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    user_id = create(client, c, admin, OBSERVER, "observer")
    with other_client(client, headers=dict(CSRF)) as obs:
        enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        assert obs.get("/api/v1/auth/me").status_code == 200
        r = client.patch(
            f"/api/v1/users/{user_id}", json={"disabled": True}, headers=step_up(c, admin.secret)
        )
        assert r.status_code == 200 and r.json()["disabled"] is True
        assert obs.get("/api/v1/auth/me").status_code == 401
        r = obs.post(
            "/api/v1/auth/login", json={"username": OBSERVER, "password": OBSERVER_PASSWORD}
        )
        assert r.status_code == 401
    r = client.patch(f"/api/v1/users/{user_id}", json={}, headers=step_up(c, admin.secret))
    assert r.status_code == 200
    r = client.patch(
        "/api/v1/users/00000000-0000-7000-8000-000000000000",
        json={"disabled": True},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 404


def test_reset_2fa(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    user_id = create(client, c, admin, OBSERVER, "observer")
    with other_client(client, headers=dict(CSRF)) as obs:
        old_secret, _ = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        r = client.post(f"/api/v1/users/{user_id}/reset-2fa", headers=step_up(c, admin.secret))
        assert r.status_code == 200 and r.json()["mfa_enrolled"] is False
        assert obs.get("/api/v1/auth/me").status_code == 401
        new_secret, _ = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        assert new_secret != old_secret
    listed = {u["username"]: u for u in client.get("/api/v1/users").json()}
    assert listed[OBSERVER]["mfa_enrolled"] is True
    assert set(listed[OBSERVER]) == {
        "id",
        "username",
        "role",
        "language",
        "disabled",
        "mfa_enrolled",
        "oidc_linked",
        "has_password",
        "created_at",
    }


def test_audit_filters_pagination_export(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    create(client, c, admin, OBSERVER, "observer")
    page = client.get("/api/v1/audit", params={"limit": 2}).json()
    assert len(page["items"]) == 2 and page["total"] > 2
    nxt = client.get("/api/v1/audit", params={"limit": 2, "offset": 2}).json()
    assert {e["id"] for e in nxt["items"]}.isdisjoint({e["id"] for e in page["items"]})
    created = client.get("/api/v1/audit", params={"action": "user.create"}).json()
    assert created["total"] == 1
    entry = created["items"][0]
    assert entry["detail"] == {"username": OBSERVER, "role": "observer"}
    me = client.get("/api/v1/auth/me").json()["id"]
    assert client.get("/api/v1/audit", params={"actor": me}).json()["total"] >= 1
    assert client.get("/api/v1/audit", params={"outcome": "denied"}).json()["total"] == 0
    assert client.get("/api/v1/audit", params={"outcome": "bogus"}).status_code == 422
    at = entry["at"]
    assert (
        client.get("/api/v1/audit", params={"from": at, "action": "user.create"}).json()["total"]
        == 1
    )
    assert (
        client.get("/api/v1/audit", params={"to": at, "action": "user.create"}).json()["total"] == 0
    )

    r = client.get("/api/v1/audit/export", params={"format": "csv", "action": "user.create"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert [row["action"] for row in rows] == ["user.create"]
    r = client.get("/api/v1/audit/export", params={"format": "json"})
    assert r.status_code == 200
    data = json.loads(r.text)
    assert any(e["action"] == "user.create" for e in data)
    assert client.get("/api/v1/audit/export", params={"format": "xml"}).status_code == 422
    assert client.get("/api/v1/audit", params={"action": "audit.export"}).json()["total"] == 2


def test_refused_request_does_not_spend_the_step_up_code(
    env: tuple[TestClient, Admin], c: Clock
) -> None:
    client, admin = env
    create(client, c, admin, OBSERVER, "observer")
    header = step_up(c, admin.secret)
    taken = {"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"}
    assert client.post("/api/v1/users", json=taken, headers=header).status_code == 409
    weak = {"username": "weak-example", "password": "short", "role": "observer"}
    assert client.post("/api/v1/users", json=weak, headers=header).status_code == 422
    invalid = {"username": "x-example", "password": OBSERVER_PASSWORD, "role": "root"}
    assert client.post("/api/v1/users", json=invalid, headers=header).status_code == 422
    me = client.get("/api/v1/auth/me").json()["id"]
    r = client.patch(f"/api/v1/users/{me}", json={"disabled": True}, headers=header)
    assert r.status_code == 409
    # Corrected request, same code: accepted; then the code is spent.
    fixed = {"username": "fixed-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    assert client.post("/api/v1/users", json=fixed, headers=header).status_code == 201
    again = {"username": "again-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    r = client.post("/api/v1/users", json=again, headers=header)
    assert r.status_code == 403 and r.headers["x-ferryway-step-up"] == "required"


def test_new_user_language_defaults_to_installation_language(
    env: tuple[TestClient, Admin], c: Clock
) -> None:
    client, admin = env
    body = {"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"}
    r = client.post("/api/v1/users", json=body, headers=step_up(c, admin.secret))
    assert r.status_code == 201 and r.json()["language"] == GLOBALS["language"] == "it"
    body = {"username": "en-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    r = client.post(
        "/api/v1/users", json={**body, "language": "en"}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 201 and r.json()["language"] == "en"


def test_audit_actor_filter_accepts_username(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    create(client, c, admin, OBSERVER, "observer")
    by_name = client.get("/api/v1/audit", params={"actor": ADMIN_NAME.upper()}).json()
    me = client.get("/api/v1/auth/me").json()["id"]
    by_id = client.get("/api/v1/audit", params={"actor": me}).json()
    assert by_name["total"] == by_id["total"] >= 2
    assert {e["actor_name"] for e in by_name["items"]} == {ADMIN_NAME}
    assert client.get("/api/v1/audit", params={"actor": "nobody-example"}).json()["total"] == 0


def test_audit_time_filters_need_a_time_zone(env: tuple[TestClient, Admin]) -> None:
    client, _admin = env
    for params in ({"from": "2026-12-01T00:00:00"}, {"to": "2026-12-01"}):
        r = client.get("/api/v1/audit", params=params)
        assert r.status_code == 422, params
        r = client.get("/api/v1/audit/export", params=params)
        assert r.status_code == 422, params
    r = client.get("/api/v1/audit", params={"from": "2026-12-01T00:00:00+01:00"})
    assert r.status_code == 200


def test_refused_changes_are_audited(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    create(client, c, admin, OBSERVER, "observer")
    header = step_up(c, admin.secret)
    unknown = "00000000-0000-7000-8000-000000000000"
    me = client.get("/api/v1/auth/me").json()["id"]
    for method, path, body, status, code in (
        ("POST", "/api/v1/users", {"username": OBSERVER, "role": "admin"}, 409, "username_taken"),
        ("POST", "/api/v1/users", {"username": "bad name"}, 422, "username_invalid"),
        ("POST", "/api/v1/users", {"password": "short"}, 422, "password_policy"),
        ("PATCH", f"/api/v1/users/{me}", {"disabled": True}, 409, "last_admin"),
        ("PATCH", f"/api/v1/users/{unknown}", {"role": "admin"}, 404, "not_found"),
        ("POST", f"/api/v1/users/{unknown}/reset-2fa", None, 404, "not_found"),
    ):
        if path == "/api/v1/users":
            body = (
                {"username": "new-example", "password": OBSERVER_PASSWORD}
                | {"role": "observer"}
                | (body or {})
            )
        r = client.request(method, path, json=body, headers=header)
        assert (r.status_code, r.json()["code"]) == (status, code), path
        assert "short" not in r.text
    entries = client.get("/api/v1/audit", params={"outcome": "failure", "limit": 100}).json()
    refused = sorted(
        (e["action"], e["detail"]["reason"], e["target"])
        for e in entries["items"]
        if e["action"].startswith("user.")
    )
    assert refused == [
        ("user.create", "password_policy", None),
        ("user.create", "username_invalid", None),
        ("user.create", "username_taken", None),
        ("user.reset_2fa", "not_found", f"user:{unknown}"),
        ("user.update", "last_admin", f"user:{me}"),
        ("user.update", "not_found", f"user:{unknown}"),
    ]
    taken = next(e for e in entries["items"] if e["detail"].get("reason") == "username_taken")
    assert taken["detail"] == {"reason": "username_taken", "role": "admin", "username": OBSERVER}
    assert taken["actor_name"] == ADMIN_NAME
    # Refusals did not spend the code.
    fixed = {"username": "fixed-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    assert client.post("/api/v1/users", json=fixed, headers=header).status_code == 201


def test_every_step_up_route_spends_the_code() -> None:
    """A route guarded by require_step_up must take the StepUp and spend it (else the code
    could be replayed)."""

    def uses_step_up(dependant: Any) -> bool:
        return any(
            sub.call is require_step_up or uses_step_up(sub) for sub in dependant.dependencies
        )

    modules = (audit_api, auth_api, setup_api, users_api)
    routes = [r for module in modules for r in module.router.routes]
    guarded = [r for r in routes if isinstance(r, APIRoute) and uses_step_up(r.dependant)]
    assert len(guarded) == 4
    for route in guarded:
        hints = typing.get_type_hints(route.endpoint, include_extras=True)
        assert StepUpCode in hints.values(), route.path
        assert "step_up.spend(db)" in inspect.getsource(route.endpoint), route.path
