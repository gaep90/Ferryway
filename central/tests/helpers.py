"""Helpers for API tests: a controllable clock, a running app, the setup wizard, login.

All secrets here are throwaway test values.
"""

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ferryway_central import clock
from ferryway_central.app import create_app
from ferryway_central.auth.deps import STEP_UP_HEADER
from ferryway_central.config import Settings
from ferryway_central.security import totp

BASE_URL = "https://testserver"
CSRF = {"X-Requested-With": "ferryway"}
ADMIN_NAME = "admin-example"
ADMIN_PASSWORD = "test-only-admin-pass-1"  # noqa: S105 - fake test value
CODE_RE = re.compile(r"^Setup code: ([A-Z2-7-]+)$")


class Clock:
    """Source for :func:`ferryway_central.clock.utcnow`; starts just after a TOTP step boundary."""

    def __init__(self) -> None:
        real = datetime.now(UTC).replace(microsecond=0)
        self.now = real - timedelta(seconds=real.timestamp() % totp.INTERVAL - 1)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def next_step(self) -> None:
        """Move to the next TOTP step (a new code)."""
        self.advance(seconds=totp.INTERVAL)

    def code(self, secret: str) -> str:
        return totp.code_at(secret, self.now)


def install_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Control every timestamp of the central (all modules read the time via the clock)."""
    c = Clock()
    monkeypatch.setattr(clock, "_source", c)
    return c


def _never() -> None:
    raise AssertionError("lease lost")


def setup_codes(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Setup codes logged so far (one per start in setup mode)."""
    found = []
    for record in caplog.records:
        match = CODE_RE.match(record.getMessage())
        if match and record.levelno == logging.WARNING:
            found.append(match.group(1))
    return found


@contextmanager
def running(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> Iterator[tuple[TestClient, str | None]]:
    """Start the app; yields the client (CSRF header preset) and the new setup code, if any."""
    before = len(setup_codes(caplog))
    app = create_app(settings, on_lease_lost=_never)
    with TestClient(app, base_url=BASE_URL, headers=dict(CSRF)) as client:
        codes = setup_codes(caplog)
        yield client, codes[-1] if len(codes) > before else None


@dataclass
class Admin:
    username: str
    password: str
    secret: str
    recovery_codes: list[str]
    master_key: str
    extra: dict[str, Any] = field(default_factory=dict)


@contextmanager
def other_client(client: TestClient, **kwargs: Any) -> Iterator[TestClient]:
    """A second browser on the same running app (its own cookies, same event loop)."""
    browser = TestClient(client.app, base_url=BASE_URL, **kwargs)
    browser.portal = client.portal
    try:
        yield browser
    finally:
        browser.portal = None
        browser.close()


def sc(code: str | None) -> dict[str, str]:
    assert code is not None
    return {"X-Setup-Code": code}


def wizard_admin(client: TestClient, code: str | None, c: Clock) -> tuple[str, list[str]]:
    """Steps 2-3; returns the TOTP secret and recovery codes."""
    r = client.post(
        "/api/v1/setup/admin",
        json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
        headers=sc(code),
    )
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    r = client.post("/api/v1/setup/admin/totp", json={"code": c.code(secret)}, headers=sc(code))
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"]


def wizard_key(client: TestClient, code: str | None) -> str:
    """Steps 4-5; returns the master key text."""
    r = client.post("/api/v1/setup/master-key", headers=sc(code))
    assert r.status_code == 200, r.text
    key = r.json()["master_key"]
    confirm_key(client, code, key, r.json()["confirm_groups"])
    return str(key)


def confirm_key(client: TestClient, code: str | None, key: str, groups: list[int]) -> None:
    parts = key.split("-")
    r = client.post(
        "/api/v1/setup/master-key/confirm",
        json={"groups": {str(i): parts[i - 1].lower() for i in groups}},
        headers=sc(code),
    )
    assert r.status_code == 200, r.text


GLOBALS = {
    "agent_host": "central.example.test",
    "agent_port": 8443,
    "timezone": "Europe/Rome",
    "language": "it",
}


def wizard_rest(client: TestClient, code: str | None) -> None:
    """Steps 6-7."""
    r = client.post("/api/v1/setup/globals", json=GLOBALS, headers=sc(code))
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/setup/finish", headers=sc(code))
    assert r.status_code == 200, r.text


def complete_setup(client: TestClient, code: str | None, c: Clock) -> Admin:
    secret, recovery = wizard_admin(client, code, c)
    key = wizard_key(client, code)
    wizard_rest(client, code)
    return Admin(ADMIN_NAME, ADMIN_PASSWORD, secret, recovery, key)


def login(client: TestClient, c: Clock, username: str, password: str, secret: str) -> Any:
    """Full login with a fresh TOTP step; returns the response body of ``/auth/mfa``."""
    c.next_step()
    r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/v1/auth/mfa",
        json={"challenge_id": r.json()["challenge_id"], "code": c.code(secret)},
    )
    assert r.status_code == 200, r.text
    return r.json()


def step_up(c: Clock, secret: str) -> dict[str, str]:
    """Header with a fresh code (moves the clock to the next step)."""
    c.next_step()
    return {STEP_UP_HEADER: c.code(secret)}


def enrol_user(client: TestClient, c: Clock, username: str, password: str) -> tuple[str, list[str]]:
    """First login of a user created by an admin (in a fresh client); returns secret, codes."""
    r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["purpose"] == "enrol"
    secret = totp_secret(body["otpauth"])
    c.next_step()
    r = client.post(
        "/api/v1/auth/mfa", json={"challenge_id": body["challenge_id"], "code": c.code(secret)}
    )
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"]


def totp_secret(otpauth: str) -> str:
    match = re.search(r"[?&]secret=([A-Z2-7]+)", otpauth)
    assert match is not None
    return match.group(1)


@contextmanager
def session_of(client: TestClient) -> Iterator[Callable[[Any], list[Any]]]:
    """Run ORM queries on the running app's database from a test: ``db(select(...))`` returns
    the rows (on the app's event loop)."""
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    portal = client.portal
    assert portal is not None

    async def _rows(statement: Any) -> list[Any]:
        async with runtime.session_factory() as session:
            return list(await session.scalars(statement))

    yield lambda statement: portal.call(_rows, statement)


def settle(client: TestClient) -> None:
    """Wait for triggered Portainer matching (instance saved, node connected) and the
    definition reads it requests: background work never changes a result being checked.
    Triggers run at once in tests (see ``conftest.immediate_portainer_triggers``)."""
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    portal = client.portal
    assert portal is not None and runtime.portainer is not None
    portal.call(runtime.portainer.idle)
