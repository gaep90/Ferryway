"""Login with TOTP, enrolment, lockout, sessions, CSRF, own account."""

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ferryway_central.auth.deps import STEP_UP_HEADER
from ferryway_central.auth.flow import LOGIN_FAILED
from ferryway_central.auth.ratelimit import LOGIN_MAX_FAILURES, LOGIN_WINDOW, FailureLimiter
from ferryway_central.config import Settings
from ferryway_central.security import passwords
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

USER_PASSWORD = "test-only-user-pass-1"  # noqa: S105 - fake test value
NEW_PASSWORD = "test-only-new-pass-22"  # noqa: S105 - fake test value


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
        yield client, admin


def start(client: TestClient, username: str = ADMIN_NAME, password: str = ADMIN_PASSWORD) -> object:
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


def mfa(client: TestClient, challenge: str, code: str) -> object:
    return client.post("/api/v1/auth/mfa", json={"challenge_id": challenge, "code": code})


def test_login_happy_path_and_cookie(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    assert client.get("/api/v1/auth/me").status_code == 401
    c.next_step()
    r = start(client)
    assert r.status_code == 200  # type: ignore[attr-defined]
    body = r.json()  # type: ignore[attr-defined]
    assert body["purpose"] == "login" and body["otpauth"] is None
    r = mfa(client, body["challenge_id"], c.code(admin.secret))
    assert r.status_code == 200  # type: ignore[attr-defined]
    cookie = r.headers["set-cookie"]  # type: ignore[attr-defined]
    assert cookie.startswith("ferryway_session=")
    lowered = cookie.lower()
    for attr in ("httponly", "samesite=strict", "secure", "path=/"):
        assert attr in lowered
    me = client.get("/api/v1/auth/me").json()
    assert me["username"] == ADMIN_NAME and me["mfa_enrolled"] is True
    assert client.get("/api/v1/auth/me").headers["cache-control"] == "no-store"


def test_username_is_case_insensitive(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME.upper(), ADMIN_PASSWORD, admin.secret)
    assert client.get("/api/v1/auth/me").status_code == 200


def test_unknown_user_and_wrong_password_look_the_same(env: tuple[TestClient, Admin]) -> None:
    client, _admin = env
    unknown = start(client, "nobody-example", ADMIN_PASSWORD)
    wrong = start(client, ADMIN_NAME, "wrong-password-123")
    assert unknown.status_code == wrong.status_code == 401  # type: ignore[attr-defined]
    assert unknown.json() == wrong.json() == {"detail": LOGIN_FAILED, "code": "login_failed"}  # type: ignore[attr-defined]


def test_wrong_code_and_challenge_limit(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    c.next_step()
    challenge = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    good = c.code(admin.secret)
    bad = "000000" if good != "000000" else "111111"
    for _ in range(4):
        assert mfa(client, challenge, bad).status_code == 401  # type: ignore[attr-defined]
    # Fifth failure locks the user (423: start again later), and the challenge is gone (410).
    r = mfa(client, challenge, bad)
    assert r.status_code == 423  # type: ignore[attr-defined]
    assert "locked" in r.json()["detail"]  # type: ignore[attr-defined]
    r = mfa(client, challenge, good)
    assert r.status_code == 410  # type: ignore[attr-defined]
    assert "log in again" in r.json()["detail"]  # type: ignore[attr-defined]


def test_expired_challenge_is_gone(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    c.next_step()
    challenge = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    c.advance(minutes=5, seconds=1)
    r = mfa(client, challenge, c.code(admin.secret))
    assert r.status_code == 410  # type: ignore[attr-defined]
    assert "log in again" in r.json()["detail"]  # type: ignore[attr-defined]


def test_locked_user_gets_423_at_the_code_step(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    c.next_step()
    challenge = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    for _ in range(5):  # the password is right but the account gets locked meanwhile
        start(client, ADMIN_NAME, "wrong-password-123")
    r = mfa(client, challenge, c.code(admin.secret))
    assert r.status_code == 423  # type: ignore[attr-defined]


def test_totp_step_replay_refused(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    used = c.code(admin.secret)
    client.post("/api/v1/auth/logout")
    second = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    r = mfa(client, second, used)
    assert r.status_code == 401  # type: ignore[attr-defined]
    # The previous step's code is inside the window but older than the last used step.
    c.next_step()
    r = mfa(client, second, used)
    assert r.status_code == 401  # type: ignore[attr-defined]
    r = mfa(client, second, c.code(admin.secret))
    assert r.status_code == 200  # type: ignore[attr-defined]


def test_lockout_after_five_failures(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    for _ in range(5):
        assert start(client, ADMIN_NAME, "wrong-password-123").status_code == 401  # type: ignore[attr-defined]
    # Locked: even the right password is refused, with the same message.
    r = start(client)
    assert r.status_code == 401  # type: ignore[attr-defined]
    assert r.json() == {"detail": LOGIN_FAILED, "code": "login_failed"}  # type: ignore[attr-defined]
    c.advance(minutes=4)
    assert start(client).status_code == 401  # type: ignore[attr-defined]
    c.advance(minutes=1, seconds=1)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    entries = client.get("/api/v1/audit", params={"action": "auth.locked"}).json()
    assert entries["total"] == 1
    assert entries["items"][0]["outcome"] == "denied"


def test_lockout_counts_password_and_code_failures(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    for _ in range(3):
        start(client, ADMIN_NAME, "wrong-password-123")
    c.next_step()
    challenge = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    good = c.code(admin.secret)
    bad = "000000" if good != "000000" else "111111"
    assert mfa(client, challenge, bad).status_code == 401  # type: ignore[attr-defined]
    r = mfa(client, challenge, bad)  # fifth consecutive failure
    assert r.status_code == 423  # type: ignore[attr-defined]
    assert start(client).status_code == 401  # type: ignore[attr-defined]


def test_session_idle_and_absolute_expiry(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    c.advance(minutes=29)
    assert client.get("/api/v1/auth/me").status_code == 200  # refreshes the idle timer
    c.advance(minutes=29)
    assert client.get("/api/v1/auth/me").status_code == 200
    c.advance(minutes=30, seconds=1)
    assert client.get("/api/v1/auth/me").status_code == 401

    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    for _ in range(12 * 3 - 1):
        c.advance(minutes=20)
        assert client.get("/api/v1/auth/me").status_code == 200
    c.advance(minutes=20)
    assert client.get("/api/v1/auth/me").status_code == 401  # 12 h absolute limit


def test_background_requests_do_not_refresh_the_idle_timer(
    env: tuple[TestClient, Admin], c: Clock
) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    background = {"X-Ferryway-Background": "1"}
    # A page that refreshes itself every few seconds, with nobody using it.
    for _ in range(29):
        c.advance(minutes=1)
        assert client.get("/api/v1/nodes", headers=background).status_code == 200
    c.advance(minutes=1, microseconds=1)
    assert client.get("/api/v1/nodes", headers=background).status_code == 401
    # A request without the mark is user activity and refreshes the timer.
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    c.advance(minutes=29)
    assert client.get("/api/v1/nodes").status_code == 200
    c.advance(minutes=29)
    assert client.get("/api/v1/nodes", headers=background).status_code == 200


def test_logout_revokes_session(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    token = client.cookies.get("ferryway_session")
    assert token
    r = client.post("/api/v1/auth/logout")
    assert r.status_code == 204
    assert "ferryway_session" not in client.cookies
    with other_client(client, cookies={"ferryway_session": token}) as stolen:
        assert stolen.get("/api/v1/auth/me").status_code == 401


def test_missing_csrf_header_refused(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with other_client(client, cookies=dict(client.cookies)) as bare:
        r = bare.post("/api/v1/auth/logout")
        assert r.status_code == 403
        assert "X-Requested-With" in r.json()["detail"]
        assert r.headers["x-frame-options"] == "DENY"
        r = bare.patch("/api/v1/auth/me", json={"language": "it"})
        assert r.status_code == 403
        assert bare.get("/api/v1/auth/me").status_code == 200  # GET needs no header
        r = bare.post(
            "/api/v1/auth/login",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r.status_code == 403
    assert client.get("/api/v1/auth/me").status_code == 200  # still logged in


def test_recovery_code_login_single_use(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    code = admin.recovery_codes[0]
    challenge = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    r = mfa(client, challenge, code.lower())
    assert r.status_code == 200, r.text  # type: ignore[attr-defined]
    client.post("/api/v1/auth/logout")
    challenge = start(client).json()["challenge_id"]  # type: ignore[attr-defined]
    assert mfa(client, challenge, code).status_code == 401  # type: ignore[attr-defined]
    r = mfa(client, challenge, admin.recovery_codes[1].replace("-", ""))
    assert r.status_code == 200  # type: ignore[attr-defined]
    entries = client.get("/api/v1/audit", params={"action": "auth.login", "outcome": "success"})
    details = [e["detail"] for e in entries.json()["items"]]
    assert {"method": "recovery-code", "codes_left": 8} in details


def test_new_user_enrols_at_first_login(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    r = client.post(
        "/api/v1/users",
        json={"username": "observer-example", "password": USER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201, r.text
    assert r.json()["mfa_enrolled"] is False
    with other_client(client, headers=dict(CSRF)) as browser:
        secret, codes = enrol_user(browser, c, "observer-example", USER_PASSWORD)
        assert len(codes) == 10
        assert browser.get("/api/v1/auth/me").json()["mfa_enrolled"] is True
        browser.post("/api/v1/auth/logout")
        # Second login: a normal code, no new enrolment.
        body = start(browser, "observer-example", USER_PASSWORD).json()  # type: ignore[attr-defined]
        assert body["purpose"] == "login"
        c.next_step()
        assert mfa(browser, body["challenge_id"], c.code(secret)).status_code == 200  # type: ignore[attr-defined]


def test_enrolment_needs_valid_code(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    client.post(
        "/api/v1/users",
        json={"username": "user-example", "password": USER_PASSWORD, "role": "admin"},
        headers=step_up(c, admin.secret),
    )
    with other_client(client, headers=dict(CSRF)) as browser:
        body = start(browser, "user-example", USER_PASSWORD).json()  # type: ignore[attr-defined]
        assert body["purpose"] == "enrol" and body["otpauth"].startswith("otpauth://totp/")
        r = mfa(browser, body["challenge_id"], "000000")
        assert r.status_code == 401  # type: ignore[attr-defined]
        assert browser.get("/api/v1/auth/me").status_code == 401


def test_update_own_language(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    r = client.patch("/api/v1/auth/me", json={"language": "en"})
    assert r.status_code == 200 and r.json()["language"] == "en"
    assert client.patch("/api/v1/auth/me", json={"language": "xx"}).status_code == 422


def test_overview_preferences_belong_to_the_account(
    env: tuple[TestClient, Admin], c: Clock
) -> None:
    """The view of the Overview and its options follow the user, not the browser."""
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    url = "/api/v1/auth/me"
    initial = client.get(url).json()["overview"]
    assert initial == {
        "view": "table",
        "sections": ["fix", "stacks", "rounds", "destinations", "repositories"],
        "hidden": [],
        "columns": ["kind", "health", "last", "days", "next"],
        "density": "comfortable",
        "grouping": "node",
        "days": 14,
    }
    chosen = {
        **initial,
        "view": "calendar",
        "sections": ["stacks", "fix", "rounds", "destinations", "repositories"],
        "hidden": ["repositories"],
        "days": 28,
    }
    r = client.patch(url, json={"overview": chosen})
    assert r.status_code == 200 and r.json()["overview"] == chosen
    # The language alone leaves them as they are, and the other way round.
    assert client.patch(url, json={"language": "en"}).json()["overview"] == chosen
    assert client.get(url).json()["overview"] == chosen
    for wrong in (
        {"view": "other"},
        {"days": 5},
        {"hidden": ["stacks"]},
        {"sections": ["fix", "stacks"]},
        {"sections": ["fix", "fix", "stacks", "rounds", "destinations"]},
        {"columns": ["kind", "kind"]},
        {"surprise": 1},
    ):
        r = client.patch(url, json={"overview": {**chosen, **wrong}})
        assert r.status_code == 422, wrong
    assert client.patch(url, json={}).status_code == 422
    assert client.get(url).json()["overview"] == chosen


def test_password_change(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with other_client(client, headers=dict(CSRF)) as second:
        login(second, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        body = {"current": ADMIN_PASSWORD, "new": NEW_PASSWORD}
        r = client.post("/api/v1/auth/me/password", json=body)
        assert r.status_code == 403
        assert r.headers["x-ferryway-step-up"] == "required"
        header = step_up(c, admin.secret)
        r = client.post(
            "/api/v1/auth/me/password",
            json={"current": "wrong-password-123", "new": NEW_PASSWORD},
            headers=header,
        )
        assert r.status_code == 422 and r.json()["code"] == "current_password_wrong"
        r = client.post(
            "/api/v1/auth/me/password",
            json={"current": ADMIN_PASSWORD, "new": "short"},
            headers=header,
        )
        assert r.status_code == 422 and r.json()["code"] == "password_policy"
        # Refused requests did not spend the code.
        r = client.post("/api/v1/auth/me/password", json=body, headers=header)
        assert r.status_code == 204, r.text
        r = client.post("/api/v1/auth/me/password", json=body, headers=header)
        assert r.status_code == 403  # now spent
        entries = client.get(
            "/api/v1/audit", params={"action": "user.password", "outcome": "failure"}
        ).json()["items"]
        assert sorted(e["detail"]["reason"] for e in entries) == [
            "current_password_wrong",
            "password_policy",
        ]
        assert client.get("/api/v1/auth/me").status_code == 200  # this session stays
        assert second.get("/api/v1/auth/me").status_code == 401  # the others are closed
    client.post("/api/v1/auth/logout")
    assert start(client).status_code == 401  # type: ignore[attr-defined]
    login(client, c, ADMIN_NAME, NEW_PASSWORD, admin.secret)


def test_step_up_header_name() -> None:
    assert STEP_UP_HEADER == "X-Ferryway-Totp"


def test_failures_per_address_are_limited(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    with other_client(client, headers=dict(CSRF)) as attacker:
        for i in range(LOGIN_MAX_FAILURES):
            # Unknown usernames count too (no account lock would stop them).
            r = start(attacker, f"nobody-{i}-example", "wrong-password-123")
            assert r.status_code == 401  # type: ignore[attr-defined]
        r = start(attacker)
        assert r.status_code == 429  # type: ignore[attr-defined]
        assert "15 minutes" in r.json()["detail"]  # type: ignore[attr-defined]
        r = attacker.post(
            "/api/v1/auth/mfa",
            json={"challenge_id": "00000000-0000-7000-8000-000000000000", "code": "123456"},
        )
        assert r.status_code == 429
    # All test clients share one address: the limit applies to the admin too, until it expires.
    c.advance(minutes=15, seconds=1)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)


def test_busy_password_hasher_answers_429(
    env: tuple[TestClient, Admin], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _admin = env
    monkeypatch.setattr(passwords, "MAX_QUEUED", 0)
    r = start(client)
    assert r.status_code == 429  # type: ignore[attr-defined]
    assert "busy" in r.json()["detail"]  # type: ignore[attr-defined]


def test_client_address_from_trusted_proxy(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    # TestClient connects from the host "testclient".
    settings = Settings(
        data_dir=tmp_path / "data", database_url=database_url, trusted_proxies="testclient"
    )
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        proxied = {"X-Forwarded-For": "192.0.2.10"}
        r = client.post(
            "/api/v1/auth/login",
            json={"username": "nobody-example", "password": "wrong-password-123"},
            headers=proxied,
        )
        assert r.status_code == 401
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        entries = client.get(
            "/api/v1/audit", params={"action": "auth.login", "outcome": "failure"}
        ).json()["items"]
        assert [e["ip"] for e in entries] == ["192.0.2.10"]
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, _code):
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        r = client.post(
            "/api/v1/auth/login",
            json={"username": "other-example", "password": "wrong-password-123"},
            headers={"X-Forwarded-For": "192.0.2.11"},
        )
        entries = client.get(
            "/api/v1/audit", params={"action": "auth.login", "outcome": "failure"}
        ).json()["items"]
        assert "192.0.2.11" not in {e["ip"] for e in entries}  # untrusted peer: header ignored
        warnings = [r for r in caplog.records if "FERRYWAY_TRUSTED_PROXIES" in r.getMessage()]
        assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
        client.get("/api/v1/auth/me", headers={"X-Forwarded-For": "192.0.2.12"})
        warnings = [r for r in caplog.records if "FERRYWAY_TRUSTED_PROXIES" in r.getMessage()]
        assert len(warnings) == 1  # once per peer


def test_failures_of_all_clients_are_limited(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    runtime.login_limiter = FailureLimiter(
        LOGIN_MAX_FAILURES, LOGIN_WINDOW, global_max=3, name="failed sign-ins"
    )
    for i in range(3):
        r = start(client, f"nobody-{i}-example", "wrong-password-123")
        assert r.status_code == 401  # type: ignore[attr-defined]
    r = start(client)
    assert r.status_code == 429  # type: ignore[attr-defined]
    assert r.json()["code"] == "too_many_sign_ins"  # type: ignore[attr-defined]
    c.advance(minutes=15, seconds=1)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
