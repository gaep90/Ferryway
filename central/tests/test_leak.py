"""Leak test: run the whole API flow, then look for every secret it handled in the captured
logs, every API response (body and headers), the audit log and the raw database rows.

Secrets may appear only in the one-time responses: TOTP secret (setup admin step, enrolment at
login), recovery codes (setup TOTP step, enrolment at login), master key (setup master key
step), session token (Set-Cookie of ``/auth/mfa``), node enrolment token (``/nodes/enrollment``).
The internal proxy secret appears nowhere.
The setup code may appear only in the log.
"""

import asyncio
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.engine import create_engine
from ferryway_central.db.models import Base
from ferryway_central.security import totp
from tests.agents import agent_client, enroll, new_csr
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Clock,
    enrol_user,
    install_clock,
    other_client,
    running,
    sc,
    step_up,
    totp_secret,
)

USER = "leak-user-example"
USER_PASSWORD = "test-only-leak-user-1"  # noqa: S105 - fake test value
NEW_PASSWORD = "test-only-leak-new-22"  # noqa: S105 - fake test value
WRONG_PASSWORD = "test-only-wrong-pass-3"  # noqa: S105 - fake test value

# Paths whose response may carry a secret of the given kind, once.
ONE_TIME = {
    "/api/v1/setup/admin": {"totp_secret"},
    "/api/v1/setup/admin/totp": {"recovery_code"},
    "/api/v1/setup/master-key": {"master_key"},
    "/api/v1/auth/login": {"totp_secret"},
    "/api/v1/auth/mfa": {"recovery_code", "session_token"},
    "/api/v1/nodes/enrollment": {"enrollment_token"},
}


class Secrets:
    def __init__(self) -> None:
        self.by_kind: dict[str, set[str]] = defaultdict(set)

    def add(self, kind: str, value: str) -> None:
        self.by_kind[kind].add(value)
        if kind == "recovery_code":
            compact = totp.normalize_recovery_code(value)
            assert compact is not None
            self.by_kind[kind].add(compact)
        if kind == "master_key":
            self.by_kind[kind].add(value.replace("-", ""))

    def found_in(self, text: str) -> set[str]:
        return {kind for kind, values in self.by_kind.items() for v in values if v in text}


def expect(status: int, response: httpx.Response) -> httpx.Response:
    """Check the status of a step; the message names the path only, never the body."""
    assert response.status_code == status, (response.request.url.path, response.status_code)
    return response


def _record(responses: list[tuple[str, str]]) -> Any:
    def hook(response: httpx.Response) -> None:
        response.read()
        headers = "\n".join(f"{k}: {v}" for k, v in response.headers.items())
        responses.append((response.request.url.path, headers + "\n" + response.text))

    return hook


async def _dump_database(url: str) -> list[str]:
    engine = create_engine(url)
    out: list[str] = []
    try:
        async with engine.connect() as conn:
            for table in Base.metadata.sorted_tables:
                for row in await conn.execute(select(table)):
                    for value in row:
                        if isinstance(value, bytes):
                            out.append(value.decode("latin-1"))
                        else:
                            out.append(str(value))
    finally:
        await engine.dispose()
    return out


def test_no_secret_leaks(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    c: Clock = install_clock(monkeypatch)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    secrets = Secrets()
    for password in (ADMIN_PASSWORD, USER_PASSWORD, NEW_PASSWORD, WRONG_PASSWORD):
        secrets.add("password", password)
    responses: list[tuple[str, str]] = []
    setup_code = None

    def track_token(client: Any) -> None:
        token = client.cookies.get("ferryway_session")
        assert token
        secrets.add("session_token", token)

    with running(settings, caplog) as (client, code):
        setup_code = code
        assert setup_code is not None
        client.event_hooks["response"] = [_record(responses)]
        # --- wizard, with mistakes ---
        expect(
            422,
            client.post(
                "/api/v1/setup/admin",
                json={"username": ADMIN_NAME, "password": "x"},
                headers=sc(code),
            ),
        )
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
            headers=sc(code),
        )
        expect(200, r)
        admin_secret = r.json()["secret"]
        secrets.add("totp_secret", admin_secret)
        expect(
            422, client.post("/api/v1/setup/admin/totp", json={"code": "000000"}, headers=sc(code))
        )
        r = client.post(
            "/api/v1/setup/admin/totp", json={"code": c.code(admin_secret)}, headers=sc(code)
        )
        expect(200, r)
        admin_codes = r.json()["recovery_codes"]
        for rc in admin_codes:
            secrets.add("recovery_code", rc)
        r = expect(200, client.post("/api/v1/setup/master-key", headers=sc(code)))
        key, groups = r.json()["master_key"], r.json()["confirm_groups"]
        secrets.add("master_key", key)
        parts = key.split("-")
        expect(409, client.post("/api/v1/setup/master-key", headers=sc(code)))
        wrong_groups = {str(i): "2222" if parts[i - 1] != "2222" else "3333" for i in groups}
        expect(
            422,
            client.post(
                "/api/v1/setup/master-key/confirm",
                json={"groups": wrong_groups},
                headers=sc(code),
            ),
        )
        expect(
            200,
            client.post(
                "/api/v1/setup/master-key/confirm",
                json={"groups": {str(i): parts[i - 1] for i in groups}},
                headers=sc(code),
            ),
        )
        r = client.post(
            "/api/v1/setup/globals",
            json={
                "agent_host": "192.0.2.10",
                "agent_port": 8443,
                "timezone": "UTC",
                "language": "en",
            },
            headers=sc(code),
        )
        expect(200, r)
        expect(200, client.post("/api/v1/setup/finish", headers=sc(code)))

        # --- logins: wrong password, wrong code, good ---
        expect(
            401,
            client.post(
                "/api/v1/auth/login", json={"username": ADMIN_NAME, "password": WRONG_PASSWORD}
            ),
        )
        c.next_step()
        r = client.post(
            "/api/v1/auth/login", json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD}
        )
        challenge = expect(200, r).json()["challenge_id"]
        bad = "999999" if c.code(admin_secret) != "999999" else "888888"
        expect(401, client.post("/api/v1/auth/mfa", json={"challenge_id": challenge, "code": bad}))
        expect(
            200,
            client.post(
                "/api/v1/auth/mfa", json={"challenge_id": challenge, "code": admin_codes[0]}
            ),
        )
        track_token(client)

        # --- admin actions with step-up ---
        expect(
            403,
            client.post(
                "/api/v1/users",
                json={"username": USER, "password": USER_PASSWORD, "role": "observer"},
            ),
        )
        r = client.post(
            "/api/v1/users",
            json={"username": USER, "password": USER_PASSWORD, "role": "observer"},
            headers=step_up(c, admin_secret),
        )
        user_id = expect(201, r).json()["id"]
        with other_client(client, headers=dict(CSRF)) as browser:
            browser.event_hooks["response"] = [_record(responses)]
            user_secret, user_codes = enrol_user(browser, c, USER, USER_PASSWORD)
            secrets.add("totp_secret", user_secret)
            for rc in user_codes:
                secrets.add("recovery_code", rc)
            track_token(browser)
            expect(200, browser.get("/api/v1/auth/me"))
            expect(200, browser.get("/api/v1/users"))
            expect(403, browser.get("/api/v1/audit"))
        expect(
            200,
            client.patch(
                f"/api/v1/users/{user_id}",
                json={"role": "admin"},
                headers=step_up(c, admin_secret),
            ),
        )
        expect(
            200,
            client.post(f"/api/v1/users/{user_id}/reset-2fa", headers=step_up(c, admin_secret)),
        )
        with other_client(client, headers=dict(CSRF)) as browser:
            browser.event_hooks["response"] = [_record(responses)]
            r = browser.post(
                "/api/v1/auth/login", json={"username": USER, "password": USER_PASSWORD}
            )
            secrets.add("totp_secret", totp_secret(expect(200, r).json()["otpauth"]))
        # --- node enrolment: token shown once, used, reused ---
        r = client.post(
            "/api/v1/nodes/enrollment",
            json={"name": "node-example"},
            headers=step_up(c, admin_secret),
        )
        enrollment_token = expect(201, r).json()["token"]
        secrets.add("enrollment_token", enrollment_token)
        secrets.add("proxy_secret", client.app.state.agent_app.state.proxy_secret)  # type: ignore[attr-defined]
        with agent_client(client) as agent:
            agent.event_hooks["response"] = [_record(responses)]
            csr = new_csr()[1]
            expect(200, enroll(agent, enrollment_token, csr))
            expect(401, enroll(agent, enrollment_token, csr))
        expect(200, client.get("/api/v1/nodes"))
        expect(
            422,
            client.post(
                "/api/v1/auth/me/password",
                json={"current": WRONG_PASSWORD, "new": NEW_PASSWORD},
                headers=step_up(c, admin_secret),
            ),
        )
        expect(
            204,
            client.post(
                "/api/v1/auth/me/password",
                json={"current": ADMIN_PASSWORD, "new": NEW_PASSWORD},
                headers=step_up(c, admin_secret),
            ),
        )
        expect(200, client.patch("/api/v1/auth/me", json={"language": "it"}))
        expect(200, client.get("/api/v1/users"))
        expect(200, client.get("/api/v1/audit", params={"limit": 500}))
        expect(200, client.get("/api/v1/audit/export", params={"format": "csv"}))
        expect(200, client.get("/api/v1/audit/export", params={"format": "json"}))
        expect(204, client.post("/api/v1/auth/logout"))
        for _ in range(6):
            expect(
                401,
                client.post(
                    "/api/v1/auth/login", json={"username": ADMIN_NAME, "password": WRONG_PASSWORD}
                ),
            )
        # The new password is the one stored now (checked after the lock expires).
        c.advance(minutes=5, seconds=1)
        expect(
            200,
            client.post(
                "/api/v1/auth/login", json={"username": ADMIN_NAME, "password": NEW_PASSWORD}
            ),
        )

    # Every kind of secret was exercised.
    assert set(secrets.by_kind) == {
        "password",
        "totp_secret",
        "recovery_code",
        "master_key",
        "session_token",
        "enrollment_token",
        "proxy_secret",
    }
    assert len(responses) > 30

    # API responses: only the one-time ones, only their own kind.
    # Assertions compare kinds and booleans only, so a failure never prints a secret.
    for path, text in responses:
        found = secrets.found_in(text)
        assert found <= ONE_TIME.get(path, set()), (path, sorted(found))
        has_code = setup_code in text or setup_code.replace("-", "") in text
        assert not has_code, path

    # Logs: nothing but the setup code itself.
    log_text = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    leaked = sorted(secrets.found_in(log_text))
    assert leaked == []
    code_lines = log_text.count(setup_code)
    assert code_lines == 1

    # Audit detail and every stored value: no plaintext secret.
    stored = asyncio.run(_dump_database(database_url))
    found_stored = {kind for value in stored for kind in secrets.found_in(value)}
    assert found_stored == set(), sorted(found_stored)
    code_stored = any(setup_code in value for value in stored)
    assert not code_stored
