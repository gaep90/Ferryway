"""OIDC sign-in with a real provider, Dex (``./dev py-test-oidc``): link, sign in, wrong secret."""

import os
import re
import ssl
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from ferryway_central.config import Settings
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    BASE_URL,
    CSRF,
    complete_setup,
    install_clock,
    login,
    other_client,
    running,
    step_up,
)
from tests.helpers import Clock as Clock

ISSUER = os.environ.get("FERRYWAY_TEST_DEX_ISSUER", "")
CA_FILE = os.environ.get("FERRYWAY_TEST_DEX_CA", "")
pytestmark = pytest.mark.skipif(not ISSUER, reason="needs the Dex server of ./dev py-test-oidc")


def approve(url: str) -> dict[str, str]:
    """What the user does in the browser: signs in on Dex and is sent back."""
    context = ssl.create_default_context(cafile=CA_FILE)
    with httpx.Client(verify=context, follow_redirects=False, trust_env=False) as web:
        answer = web.get(url)
        for _ in range(10):
            if answer.is_redirect:
                url = urljoin(url, answer.headers["Location"])
                if url.startswith(f"{BASE_URL}/login/oidc?"):
                    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
                answer = web.get(url)
                continue
            action = re.search(r'<form method="post" action="([^"]*)"', answer.text)
            assert answer.status_code == 200 and action, (answer.status_code, url)
            url = urljoin(url, action[1].replace("&amp;", "&"))
            answer = web.post(url, data={"login": "user@example.test", "password": "password"})
    raise AssertionError("Dex did not send the browser back")


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


def test_link_and_sign_in_with_dex(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    callback = "/api/v1/auth/oidc/callback"
    settings = {
        "name": "Dex",
        "issuer": ISSUER,
        "client_id": "ferryway-example",
        "client_secret": "test-only-wrong",
        "ca_pem": Path(CA_FILE).read_text(),
    }
    app = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(app, caplog) as (client, setup_code):
        admin = complete_setup(client, setup_code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        client.headers["Origin"] = BASE_URL

        def save(**change: str) -> None:
            body = {**settings, **change}
            saved = client.put("/api/v1/settings/oidc", json=body, headers=step_up(c, admin.secret))
            assert saved.status_code == 200, saved.text

        def leave(browser: TestClient, path: str, **headers: str) -> dict[str, str]:
            left = browser.post(path, headers=headers)
            assert left.status_code == 200, left.text
            return approve(left.json()["url"])

        save()
        back = leave(client, "/api/v1/auth/me/oidc", **step_up(c, admin.secret))
        assert client.post(callback, json=back).json()["code"] == "oidc_refused"
        save(client_secret="test-only-dex-secret")  # noqa: S106 - fake test value
        back = leave(client, "/api/v1/auth/me/oidc", **step_up(c, admin.secret))
        linked = client.post(callback, json=back)
        assert linked.json() == {"purpose": "linked", "challenge_id": None, "otpauth": None}

        with other_client(client) as browser:
            browser.headers.update({**CSRF, "Origin": BASE_URL})
            answer = browser.post(callback, json=leave(browser, "/api/v1/auth/oidc/start"))
            assert answer.json()["purpose"] == "login", answer.text
            c.next_step()
            done = browser.post(
                "/api/v1/auth/mfa",
                json={"challenge_id": answer.json()["challenge_id"], "code": c.code(admin.secret)},
            )
            assert done.json()["user"]["oidc_linked"] is True, done.text

        # No longer linked, the same account is a new user, with the name Dex gives.
        gone = client.delete("/api/v1/auth/me/oidc", headers=step_up(c, admin.secret))
        assert gone.status_code == 204, gone.text
        with other_client(client) as browser:
            browser.headers.update({**CSRF, "Origin": BASE_URL})
            answer = browser.post(callback, json=leave(browser, "/api/v1/auth/oidc/start"))
            assert answer.json()["purpose"] == "enrol", answer.text
        created = [u for u in client.get("/api/v1/users").json() if u["username"] != ADMIN_NAME]
        assert [(u["role"], u["has_password"]) for u in created] == [("observer", False)]
        assert created[0]["username"] in ("user-example", "user@example.test"), created
