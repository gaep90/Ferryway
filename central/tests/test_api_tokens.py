"""Read-only API tokens: what they may read, never a write, and every way they stop."""

import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ferryway_central.config import Settings
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    step_up,
)

URL = "/api/v1/api-tokens"


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, Admin]]:
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield client, admin


def create(client: TestClient, c: Clock, admin: Admin, **body: Any) -> dict[str, Any]:
    answer = client.post(URL, json={"name": "monitoring", **body}, headers=step_up(c, admin.secret))
    assert answer.status_code == 201, answer.text
    found: dict[str, Any] = answer.json()
    return found


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def script(env: tuple[TestClient, Admin]) -> Iterator[TestClient]:
    """A client without the administrator's cookie."""
    with other_client(env[0]) as found:
        yield found


def test_reads_as_an_observer_and_never_writes(
    env: tuple[TestClient, Admin], script: TestClient, c: Clock
) -> None:
    client, admin = env
    made = create(client, c, admin)
    head = bearer(made["token"])
    assert script.get("/api/v1/nodes", headers=head).status_code == 200
    assert script.get("/api/v1/audit", headers=head).status_code == 403
    assert script.get(URL, headers=head).status_code == 403
    assert script.get("/api/v1/auth/me", headers=head).json()["role"] == "observer"
    # The administrator's cookie next to the token adds nothing.
    assert client.get("/api/v1/audit", headers=head).status_code == 403
    assert client.get("/api/v1/audit").status_code == 200
    assert client.get("/api/v1/nodes", headers=bearer("fwt_wrong")).status_code == 401

    writes = 0
    for template, operations in client.app.openapi()["paths"].items():  # type: ignore[attr-defined]
        path = re.sub(r"\{[^}]+\}", "0190a0b2-0000-7000-8000-000000000001", template)
        if not path.startswith("/api/v1/"):
            continue
        for method in {m.upper() for m in operations} - {"GET", "HEAD"}:
            answer = script.request(method, path, json={}, headers={**head, **CSRF})
            if path.startswith(("/api/v1/auth/", "/api/v1/setup/")):  # no token there at all
                assert answer.status_code >= 400, (method, path, answer.text)
                continue
            assert answer.status_code == 403, (method, path, answer.text)
            writes += 1
    assert writes > 50
    listed = client.get(URL).json()
    assert [t["state"] for t in listed] == ["active"] and listed[0]["last_used_at"]
    assert "token" not in listed[0]


def test_stops_when_expired_or_revoked(
    env: tuple[TestClient, Admin], script: TestClient, c: Clock
) -> None:
    client, admin = env
    short, never = (
        create(client, c, admin, expires_in_days=30),
        create(client, c, admin, expires_in_days=None),
    )

    def works(made: dict[str, Any]) -> bool:
        answer = script.get("/api/v1/nodes", headers=bearer(made["token"]))
        assert answer.status_code in {200, 401}
        return answer.status_code == 200

    assert works(short) and works(never)
    c.now += timedelta(days=30)
    assert not works(short) and works(never)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    revoke = f"{URL}/{never['id']}/revoke"
    assert client.post(revoke, headers=CSRF).status_code == 403  # no code
    assert works(never)
    assert client.post(revoke, headers=step_up(c, admin.secret)).json()["state"] == "revoked"
    assert not works(never)
    states = {t["id"]: t["state"] for t in client.get(URL).json()}
    assert states == {short["id"]: "expired", never["id"]: "revoked"}
    actions = [e["action"] for e in client.get("/api/v1/audit").json()["items"]]
    assert "api_token.create" in actions and "api_token.revoke" in actions


def test_stops_with_its_creator(
    env: tuple[TestClient, Admin], script: TestClient, c: Clock
) -> None:
    """A second administrator makes a token and is then disabled."""
    client, admin = env
    name, password = "admin2-example", "test-only-admin2-pw1"
    made = client.post(
        "/api/v1/users",
        json={"username": name, "password": password, "role": "admin"},
        headers=step_up(c, admin.secret),
    ).json()
    with other_client(client) as second:
        second.headers.update(CSRF)
        secret, _codes = enrol_user(second, c, name, password)
        token = create(second, c, Admin(name, password, secret, [], ""), name="theirs")["token"]
    assert script.get("/api/v1/nodes", headers=bearer(token)).status_code == 200
    answer = client.patch(
        f"/api/v1/users/{made['id']}", json={"disabled": True}, headers=step_up(c, admin.secret)
    )
    assert answer.status_code == 200, answer.text
    assert script.get("/api/v1/nodes", headers=bearer(token)).status_code == 401
    assert client.get(URL).json()[0]["state"] == "user_disabled"
