"""Setup wizard API: code, step order, master key shown once, restart resumes."""

import contextlib
import logging
import stat
from pathlib import Path

import pytest
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, User
from ferryway_central.security import keys
from ferryway_central.setup import wizard
from ferryway_central.setup.code import MAX_FAILURES
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    GLOBALS,
    Clock,
    complete_setup,
    confirm_key,
    install_clock,
    login,
    running,
    sc,
    session_of,
    setup_codes,
    wizard_admin,
    wizard_key,
    wizard_rest,
)


@pytest.fixture
def settings(tmp_path: Path, database_url: str) -> Settings:
    return Settings(data_dir=tmp_path / "data", database_url=database_url)


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


def status(client: object) -> dict[str, object]:
    r = client.get("/api/v1/setup/status")  # type: ignore[attr-defined]
    assert r.status_code == 200
    return r.json()  # type: ignore[no-any-return]


def test_setup_code_logged_once_at_warning(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    with running(settings, caplog) as (_client, code):
        assert code is not None
        assert len(code.replace("-", "")) == 26  # 128 bits in base32
        assert len(setup_codes(caplog)) == 1
        record = next(r for r in caplog.records if r.getMessage().startswith("Setup code: "))
        assert record.levelno == logging.WARNING
    with running(settings, caplog) as (_client, second):
        assert second is not None and second != code


def test_happy_path(settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock) -> None:
    with running(settings, caplog) as (client, code):
        st = status(client)
        assert (st["mode"], st["step"], st["confirm_groups"]) == ("setup", "admin", None)
        admin = complete_setup(client, code, c)
        # The proposed address belongs to the wizard: nothing of it once setup is finished.
        assert set(status(client).values()) == {"ready", None}
        assert len(admin.recovery_codes) == 10
        # Every setup call now refuses, the setup code included.
        r = client.post("/api/v1/setup/finish", headers=sc(code))
        assert r.status_code == 409
        body = login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        assert body["user"]["role"] == "admin"
        assert body["user"]["language"] == "it"  # from the globals step
        assert body["recovery_codes"] is None
        entries = client.get("/api/v1/audit", params={"limit": 100}).json()["items"]
        actions = {e["action"] for e in entries}
        assert {"setup.admin", "setup.master_key", "setup.finish", "auth.login"} <= actions
    assert keys.load_keys(settings.key_file).master == keys.parse_master_key(admin.master_key)
    assert stat.S_IMODE(settings.key_file.stat().st_mode) == 0o600
    assert not settings.setup_key_file.exists()
    # Ready after a restart too: no new setup code.
    with running(settings, caplog) as (client, code):
        assert code is None
        assert status(client)["mode"] == "ready"


def test_step_order_enforced(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        for path in ("admin/totp", "master-key", "globals", "finish"):
            body = {"code": "123456"} if path == "admin/totp" else None
            if path == "globals":
                body = GLOBALS
            r = client.post(f"/api/v1/setup/{path}", json=body, headers=sc(code))
            assert r.status_code == 409, path
            assert "current step is admin" in r.json()["detail"]
        wizard_admin(client, code, c)
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": "other-example", "password": ADMIN_PASSWORD},
            headers=sc(code),
        )
        assert r.status_code == 409  # admin confirmed: no going back
        r = client.post("/api/v1/setup/finish", headers=sc(code))
        assert r.status_code == 409
        assert status(client)["step"] == "master_key"


def test_admin_step_can_be_redone_before_totp(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        first = client.post(
            "/api/v1/setup/admin",
            json={"username": "first-example", "password": ADMIN_PASSWORD},
            headers=sc(code),
        ).json()
        second = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
            headers=sc(code),
        ).json()
        assert first["secret"] != second["secret"]
        r = client.post(
            "/api/v1/setup/admin/totp", json={"code": c.code(first["secret"])}, headers=sc(code)
        )
        assert r.status_code == 422
        r = client.post(
            "/api/v1/setup/admin/totp", json={"code": c.code(second["secret"])}, headers=sc(code)
        )
        assert r.status_code == 200
        # The same code again is a replay.
        assert status(client)["step"] == "master_key"


def test_admin_validation(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    with running(settings, caplog) as (client, code):
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": "short-pw"},
            headers=sc(code),
        )
        assert r.status_code == 422
        assert "12 characters" in r.json()["detail"]
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": "bad name", "password": ADMIN_PASSWORD},
            headers=sc(code),
        )
        assert r.status_code == 422
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD, "role": "observer"},
            headers=sc(code),
        )
        assert r.status_code == 422  # unknown fields refused
        assert status(client)["step"] == "admin"


def test_wrong_and_missing_setup_code(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    body = {"username": ADMIN_NAME, "password": ADMIN_PASSWORD}
    with running(settings, caplog) as (client, code):
        assert code is not None
        r = client.post("/api/v1/setup/admin", json=body)
        assert r.status_code == 401
        assert "setup code" in r.json()["detail"]
        wrong = "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AA"
        for _ in range(MAX_FAILURES - 1):
            r = client.post("/api/v1/setup/admin", json=body, headers=sc(wrong))
            assert r.status_code == 401
            assert r.json()["code"] == "setup_code_wrong"
        for _ in range(3):
            r = client.post("/api/v1/setup/admin", json=body, headers=sc(wrong))
            assert r.status_code == 429
            assert r.json()["code"] == "setup_code_rate_limited"
        # Wrong codes are audited, requests refused by the limit are not.
        with session_of(client) as db:
            assert len(db(select(AuditEntry).where(AuditEntry.action == "setup.code"))) == (
                MAX_FAILURES
            )
        # The right code is accepted even from a blocked address (someone sharing the owner's
        # address cannot keep the owner out); case, spaces and dashes do not matter.
        loose = code.lower().replace("-", " ")
        r = client.post("/api/v1/setup/admin", json=body, headers=sc(loose))
        assert r.status_code == 200, r.text
        c.advance(minutes=15, seconds=1)
        r = client.post("/api/v1/setup/admin", json=body, headers=sc(wrong))
        assert r.status_code == 401
        entries = client.get("/api/v1/setup/status")
        assert entries.status_code == 200
    with running(settings, caplog) as (client, new_code):
        # A restart invalidates the previous code.
        r = client.post("/api/v1/setup/admin", json=body, headers=sc(code))
        assert r.status_code == 401
        assert new_code is not None


def test_master_key_shown_once(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        assert settings.setup_key_file.exists()
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert r.status_code == 200
        key, groups = r.json()["master_key"], r.json()["confirm_groups"]
        assert len(key) == 64 and len(groups) == 2
        # Kept until the end: the admin's TOTP secret stays under it, so a lost key can be
        # replaced without re-encrypting anything.
        assert settings.setup_key_file.exists()
        again = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert again.status_code == 409
        assert again.json()["code"] == "master_key_exists"
        assert str(settings.key_file) in again.json()["detail"]
        shown_again = key in again.text
        assert not shown_again
        st = status(client)
        assert st == {
            "mode": "setup",
            "step": "master_key_confirm",
            "confirm_groups": groups,
            "agent_host": None,
            "agent_port": 8443,
        }
        parts = key.split("-")
        wrong = {str(i): "ZZZZ" if parts[i - 1] != "ZZZZ" else "YYYY" for i in groups}
        r = client.post(
            "/api/v1/setup/master-key/confirm", json={"groups": wrong}, headers=sc(code)
        )
        assert r.status_code == 422
        other = next(i for i in range(1, 14) if i not in groups)
        r = client.post(
            "/api/v1/setup/master-key/confirm",
            json={"groups": {str(other): parts[other - 1]}},
            headers=sc(code),
        )
        assert r.status_code == 422
        confirm_key(client, code, key, groups)
        assert status(client)["step"] == "globals"


def test_master_key_regenerated_before_the_check(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    url = "/api/v1/setup/master-key"
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        # Nothing to replace yet.
        r = client.post(url, json={"replace": True}, headers=sc(code))
        assert r.status_code == 409 and r.json()["code"] == "wrong_step"
        old = client.post(url, headers=sc(code)).json()
        r = client.post(url, json={"replace": True}, headers=sc(code))
        assert r.status_code == 200
        new = r.json()
        changed = new["master_key"] != old["master_key"]
        assert changed
        assert [p.name for p in settings.key_file.parent.glob("master.key*")] == ["master.key"]
        parts = old["master_key"].split("-")
        body = {"groups": {str(i): parts[i - 1] for i in new["confirm_groups"]}}
        assert client.post(f"{url}/confirm", json=body, headers=sc(code)).status_code == 422
        confirm_key(client, code, new["master_key"], new["confirm_groups"])
        # Past the check the key is final.
        r = client.post(url, json={"replace": True}, headers=sc(code))
        assert r.status_code == 409 and r.json()["code"] == "wrong_step"
    with running(settings, caplog) as (client, code):
        assert status(client)["step"] == "globals"


def test_master_key_replacement_not_saved_keeps_the_old_key(
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "/api/v1/setup/master-key"
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        old = client.post(url, headers=sc(code)).json()
        before = settings.key_file.read_bytes()

        def refuse(*_args: object) -> None:
            raise OSError("no space left")

        with monkeypatch.context() as m:
            m.setattr(keys, "write_master_key_file", refuse)
            with contextlib.suppress(OSError):
                client.post(url, json={"replace": True}, headers=sc(code))
        kept = settings.key_file.read_bytes() == before
        assert kept
        confirm_key(client, code, old["master_key"], old["confirm_groups"])


def test_master_key_file_already_present(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        keys.write_master_key_file(settings.key_file, bytes(32))
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert r.status_code == 409
        assert "never shown again" in r.json()["detail"]


def test_agent_address_proposed_from_the_environment(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    given = settings.model_copy(update={"agent_host": "agents.example.test", "agent_port": 443})
    with running(given, caplog) as (client, _code):
        st = status(client)
        assert (st["agent_host"], st["agent_port"]) == ("agents.example.test", 443)


def test_globals_validation(settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock) -> None:
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        wizard_key(client, code)
        for change in (
            {"timezone": "Mars/Olympus"},
            {"timezone": "../etc/passwd"},
            {"agent_host": "not a host"},
            {"agent_host": "-bad.example.test"},
            {"agent_port": 0},
            {"agent_port": 70000},
            {"language": "de"},
        ):
            r = client.post("/api/v1/setup/globals", json=GLOBALS | change, headers=sc(code))
            assert r.status_code == 422, change
        r = client.post(
            "/api/v1/setup/globals", json=GLOBALS | {"agent_host": "192.0.2.10"}, headers=sc(code)
        )
        assert r.status_code == 200
        assert r.json() == {"step": "finish"}


def test_restart_resumes_wizard(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        secret, _codes = wizard_admin(client, code, c)
    with running(settings, caplog) as (client, code):
        assert status(client)["step"] == "master_key"
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert r.status_code == 200
        key, groups = r.json()["master_key"], r.json()["confirm_groups"]
    with running(settings, caplog) as (client, code):
        st = status(client)
        assert st["step"] == "master_key_confirm" and st["confirm_groups"] == groups
        # The key text is never shown again.
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert r.status_code == 409
        confirm_key(client, code, key, groups)
    with running(settings, caplog) as (client, code):
        assert status(client)["step"] == "globals"
        wizard_rest(client, code)
    with running(settings, caplog) as (client, code):
        assert code is None
        # The admin TOTP enrolled before the master key existed still works.
        body = login(client, c, ADMIN_NAME, ADMIN_PASSWORD, secret)
        assert body["user"]["username"] == ADMIN_NAME


def test_api_unavailable_during_setup(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    with running(settings, caplog) as (client, _code):
        r = client.post(
            "/api/v1/auth/login", json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD}
        )
        assert r.status_code == 503
        assert client.get("/api/v1/auth/me").status_code == 503
        assert client.get("/api/v1/users").status_code == 503
        assert client.get("/api/v1/audit").status_code == 503


def test_setup_requires_csrf_header(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    with running(settings, caplog) as (client, code):
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
            headers=sc(code) | {"X-Requested-With": "XMLHttpRequest"},
        )
        assert r.status_code == 403
        assert status(client)["step"] == "admin"


def test_no_wizard_step_after_finish(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        complete_setup(client, code, c)
        runtime = client.app.state.runtime  # type: ignore[attr-defined]

        async def late_admin() -> None:
            async with runtime.session_factory() as db:
                await wizard.create_admin(
                    db, settings, username="late-example", password=ADMIN_PASSWORD, ip=None
                )

        # A step that passed the code check before /setup/finish and ran after it.
        assert client.portal is not None
        with pytest.raises(wizard.WizardError, match="already completed"):
            client.portal.call(late_admin)
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": "late-example", "password": ADMIN_PASSWORD},
            headers=sc(code),
        )
        assert r.status_code == 409
        with session_of(client) as db:
            assert [u.username for u in db(select(User))] == [ADMIN_NAME]


def _failures(client: object, action: str) -> list[object]:
    with session_of(client) as db:  # type: ignore[arg-type]
        rows = db(
            select(AuditEntry)
            .where(AuditEntry.action == action, AuditEntry.outcome == "failure")
            .order_by(AuditEntry.id)
        )
    return [row.detail["reason"] for row in rows]


def test_lost_master_key_can_be_generated_again(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    """The key text never reached the user: deleting the key file lets the wizard generate a
    new key instead of getting stuck (while running and after a restart)."""
    with running(settings, caplog) as (client, code):
        secret, _codes = wizard_admin(client, code, c)
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert r.status_code == 200
        first = r.json()["master_key"]
        settings.key_file.unlink()
        assert status(client)["step"] == "master_key"
        r = client.post("/api/v1/setup/master-key/confirm", json={"groups": {}}, headers=sc(code))
        assert r.status_code == 409
        assert r.json()["code"] == "master_key_missing"
        assert "restart" not in r.json()["detail"]
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        assert r.status_code == 200
        assert r.json()["master_key"] != first
        assert status(client)["step"] == "master_key_confirm"
    settings.key_file.unlink()  # lost again, now across a restart
    with running(settings, caplog) as (client, code):
        assert status(client)["step"] == "master_key"
        key = wizard_key(client, code)
        wizard_rest(client, code)
        assert _failures(client, "setup.master_key_confirm") == ["master_key_missing"]
    assert keys.load_keys(settings.key_file).master == keys.parse_master_key(key)
    assert not settings.setup_key_file.exists()
    with running(settings, caplog) as (client, code):
        assert code is None
        # The admin's TOTP secret was re-encrypted with the final key at the end.
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, secret)
        items = client.get("/api/v1/audit", params={"action": "setup.master_key"}).json()["items"]
        assert sorted(str(e["detail"]) for e in items) == [
            "None",
            "{'regenerated': True}",
            "{'regenerated': True}",
        ]


def test_master_key_lost_after_confirm(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        wizard_admin(client, code, c)
        wizard_key(client, code)
        settings.key_file.unlink()
        r = client.post("/api/v1/setup/globals", json=GLOBALS, headers=sc(code))
        assert r.status_code == 200
        r = client.post("/api/v1/setup/finish", headers=sc(code))
        assert r.status_code == 409
        assert r.json()["code"] == "master_key_missing"
        assert status(client)["step"] == "master_key"
        wizard_key(client, code)
        wizard_rest(client, code)
        assert status(client)["mode"] == "ready"


def test_refused_steps_are_audited(
    settings: Settings, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    with running(settings, caplog) as (client, code):
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": "bad name", "password": ADMIN_PASSWORD},
            headers=sc(code),
        )
        assert r.status_code == 422 and r.json()["code"] == "username_invalid"
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": "short"},
            headers=sc(code),
        )
        assert r.status_code == 422 and r.json()["code"] == "password_policy"
        r = client.post("/api/v1/setup/finish", headers=sc(code))
        assert r.status_code == 409 and r.json()["code"] == "wrong_step"
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
            headers=sc(code),
        )
        secret = r.json()["secret"]
        c.next_step()
        wrong = "000000" if c.code(secret) != "000000" else "111111"
        r = client.post("/api/v1/setup/admin/totp", json={"code": wrong}, headers=sc(code))
        assert r.status_code == 422 and r.json()["code"] == "code_rejected"
        r = client.post("/api/v1/setup/admin/totp", json={"code": c.code(secret)}, headers=sc(code))
        assert r.status_code == 200
        r = client.post("/api/v1/setup/master-key", headers=sc(code))
        key, groups = r.json()["master_key"], r.json()["confirm_groups"]
        parts = key.split("-")
        bad = {str(i): "ZZZZ" if parts[i - 1] != "ZZZZ" else "YYYY" for i in groups}
        r = client.post("/api/v1/setup/master-key/confirm", json={"groups": bad}, headers=sc(code))
        assert r.status_code == 422 and r.json()["code"] == "key_mismatch"
        confirm_key(client, code, key, groups)
        for change, reason in (
            ({"agent_host": "under_score.example.test"}, "host_invalid"),
            ({"agent_port": 0}, "port_invalid"),
            ({"timezone": "Mars/Olympus"}, "timezone_invalid"),
        ):
            r = client.post("/api/v1/setup/globals", json=GLOBALS | change, headers=sc(code))
            assert r.status_code == 422 and r.json()["code"] == reason
        assert _failures(client, "setup.admin") == ["username_invalid", "password_policy"]
        assert _failures(client, "setup.finish") == ["wrong_step"]
        assert _failures(client, "setup.admin_totp") == ["code_rejected"]
        assert _failures(client, "setup.master_key_confirm") == ["key_mismatch"]
        assert sorted(_failures(client, "setup.globals")) == [  # type: ignore[type-var]
            "host_invalid",
            "port_invalid",
            "timezone_invalid",
        ]
