"""OIDC sign-in against a provider of the test's own, over TLS: who gets in, and every answer that
is refused."""

import base64
import datetime as dt
import hashlib
import ipaddress
import json
import ssl
import threading
from collections.abc import Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from ferryway_central.config import Settings
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    BASE_URL,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    install_clock,
    login,
    other_client,
    running,
    step_up,
)

CLIENT_ID = "ferryway-example"
CLIENT_SECRET = "test-only-oidc: secret/1"  # noqa: S105 - fake; needs the form encoding
SETTINGS = "/api/v1/settings/oidc"


class Provider:
    """Codes are handed out by :meth:`approve`, as if the user had signed in there."""

    def __init__(self, folder: Path) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "id.example.test")])
        now = dt.datetime.now(dt.UTC)
        address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([address]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .sign(key, hashes.SHA256())
        )
        self.ca = cert.public_bytes(serialization.Encoding.PEM).decode()
        pem = folder / "provider.pem"
        pem.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            + self.ca.encode()
        )
        self.codes: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, Any] = {}
        self.document: dict[str, Any] = {}
        self.userinfo: dict[str, Any] = {}
        self.now = lambda: dt.datetime.now(dt.UTC)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None: ...

            def answer(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/app/.well-known/openid-configuration":
                    self.answer(200, outer.discovery())
                elif self.path == "/userinfo":
                    ok = self.headers.get("Authorization") == "Bearer test-only-access"
                    self.answer(200 if ok else 401, outer.userinfo if ok else {})
                else:
                    self.answer(404, {})

            def do_POST(self) -> None:
                form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                status, body = outer.token(
                    {k: v[0] for k, v in form.items()}, self.headers.get("Authorization", "")
                )
                self.answer(status, body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(pem)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.base = f"https://127.0.0.1:{self.server.server_address[1]}"
        self.issuer = f"{self.base}/app/"  # with the final slash, as Authentik does
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.base}/authorize?tenant=example",
            "token_endpoint": f"{self.base}/token",
            **self.document,
        }

    def approve(self, url: str, subject: str) -> dict[str, str]:
        """The user signs in there; returns what comes back in the address."""
        assert url.startswith(f"{self.base}/authorize?tenant=example&")
        asked = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert asked["response_type"] == "code" and asked["scope"] == "openid profile email"
        assert asked["client_id"] == CLIENT_ID and asked["code_challenge_method"] == "S256"
        assert asked["redirect_uri"] == f"{BASE_URL}/login/oidc"
        code = f"code-{len(self.codes)}"
        self.codes[code] = {**asked, "sub": subject}
        return {"code": code, "state": asked["state"]}

    def token(self, form: dict[str, str], authorization: str) -> tuple[int, dict[str, Any]]:
        basic = base64.b64encode(f"{CLIENT_ID}:test-only-oidc%3A%20secret%2F1".encode()).decode()
        posted = form.get("client_secret") == CLIENT_SECRET and form["client_id"] == CLIENT_ID
        if authorization != f"Basic {basic}" and not posted:
            return 401, {"error": "invalid_client"}
        asked = self.codes.pop(form["code"], None)
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if (
            asked is None
            or asked["code_challenge"] != challenge
            or asked["redirect_uri"] != form["redirect_uri"]
        ):
            return 400, {"error": "invalid_grant"}
        now = self.now().timestamp()
        claims = {
            "iss": self.issuer,
            "sub": asked["sub"],
            "aud": CLIENT_ID,
            "nonce": asked["nonce"],
            "iat": now,
            "exp": now + 300,
            **self.claims,
        }
        claims = {k: v for k, v in claims.items() if v is not None}
        parts = [{"alg": "RS256"}, claims]
        encoded = [
            base64.urlsafe_b64encode(json.dumps(p).encode()).rstrip(b"=").decode() for p in parts
        ]
        return 200, {"access_token": "test-only-access", "id_token": ".".join([*encoded, "c2ln"])}


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def idp(tmp_path: Path, c: Clock) -> Iterator[Provider]:
    found = Provider(tmp_path)
    found.now = lambda: c.now
    yield found
    found.server.shutdown()
    found.server.server_close()


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, Admin]]:
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        client.headers["Origin"] = BASE_URL
        yield client, admin


@pytest.fixture
def browser(env: tuple[TestClient, Admin]) -> Iterator[TestClient]:
    with other_client(env[0]) as found:
        found.headers.update({**CSRF, "Origin": BASE_URL})
        yield found


def save(client: TestClient, c: Clock, admin: Admin, idp: Provider, **change: Any) -> Any:
    body = {
        "name": "Example ID",
        "issuer": idp.issuer,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "ca_pem": idp.ca,
        **change,
    }
    return client.put(SETTINGS, json=body, headers=step_up(c, admin.secret))


def link(client: TestClient, c: Clock, admin: Admin, idp: Provider, subject: str) -> Any:
    left = client.post("/api/v1/auth/me/oidc", headers=step_up(c, admin.secret))
    assert left.status_code == 200, left.text
    return client.post("/api/v1/auth/oidc/callback", json=idp.approve(left.json()["url"], subject))


def depart(browser: TestClient) -> str:
    left = browser.post("/api/v1/auth/oidc/start")
    assert left.status_code == 200, left.text
    return str(left.json()["url"])


def test_linked_user_signs_in_with_the_code_of_ferryway(
    env: tuple[TestClient, Admin], browser: TestClient, c: Clock, idp: Provider
) -> None:
    client, admin = env
    assert browser.get("/api/v1/auth/methods").json() == {"oidc": None}
    assert browser.post("/api/v1/auth/oidc/start").json()["code"] == "oidc_off"
    saved = save(client, c, admin, idp, create_users=False)
    assert saved.status_code == 200, saved.text
    assert CLIENT_SECRET not in saved.text + client.get(SETTINGS).text
    assert browser.get(SETTINGS).status_code == 401
    assert browser.get("/api/v1/auth/methods").json() == {"oidc": "Example ID"}

    # Nobody is linked yet and new users are off: refused, and no user appears.
    back = idp.approve(depart(browser), "subject-1")
    answer = browser.post("/api/v1/auth/oidc/callback", json=back)
    assert (answer.status_code, answer.json()["code"]) == (401, "oidc_not_linked")
    assert len(client.get("/api/v1/users").json()) == 1

    assert client.post("/api/v1/auth/me/oidc").status_code == 403  # no code
    assert link(client, c, admin, idp, "subject-1").json()["purpose"] == "linked"
    assert client.get("/api/v1/auth/me").json()["oidc_linked"] is True

    back = idp.approve(depart(browser), "subject-1")
    answer = browser.post("/api/v1/auth/oidc/callback", json=back)
    assert answer.status_code == 200, answer.text
    assert answer.json()["purpose"] == "login"
    assert browser.get("/api/v1/auth/me").status_code == 401  # the second step is missing
    c.next_step()
    done = browser.post(
        "/api/v1/auth/mfa",
        json={"challenge_id": answer.json()["challenge_id"], "code": c.code(admin.secret)},
    )
    assert done.status_code == 200, done.text
    assert browser.get("/api/v1/auth/me").json()["username"] == ADMIN_NAME

    # An unlinked account no longer gets in; the password still does.
    me = client.get("/api/v1/auth/me").json()["id"]
    gone = client.delete(f"/api/v1/users/{me}/oidc", headers=step_up(c, admin.secret))
    assert gone.status_code == 204, gone.text
    back = idp.approve(depart(browser), "subject-1")
    answer = browser.post("/api/v1/auth/oidc/callback", json=back)
    assert answer.json()["code"] == "oidc_not_linked"
    login(browser, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://other.example.test"},
        {"aud": "another-client"},
        {"aud": [CLIENT_ID, "another-client"]},
        {"azp": "another-client"},
        {"nonce": "another"},
        {"nonce": None},
        {"exp": 1},
        {"exp": None},
        {"iat": 99999999999},
        {"sub": ""},
        {"sub": None},
    ],
    ids=str,
)
def test_an_id_token_for_something_else_is_refused(
    env: tuple[TestClient, Admin],
    browser: TestClient,
    c: Clock,
    idp: Provider,
    claims: dict[str, Any],
) -> None:
    client, admin = env
    save(client, c, admin, idp)
    link(client, c, admin, idp, "subject-1")
    idp.claims = claims
    back = idp.approve(depart(browser), "subject-1")
    answer = browser.post("/api/v1/auth/oidc/callback", json=back)
    assert (answer.status_code, answer.json()["code"]) == (401, "oidc_refused")


def test_an_answer_counts_once_in_its_own_browser_and_time(
    env: tuple[TestClient, Admin], browser: TestClient, c: Clock, idp: Provider
) -> None:
    client, admin = env
    save(client, c, admin, idp)
    link(client, c, admin, idp, "subject-1")
    url = "/api/v1/auth/oidc/callback"

    back = idp.approve(depart(browser), "subject-1")
    with other_client(client) as stranger:  # the address opened elsewhere
        stranger.headers.update(CSRF)
        assert stranger.post(url, json=back).json()["code"] == "oidc_expired"
    wrong = browser.post(url, json={**back, "state": "another"})
    assert wrong.json()["code"] == "oidc_expired"
    cookie = browser.cookies.get("ferryway_oidc")
    assert browser.post(url, json=back).status_code == 200
    assert browser.cookies.get("ferryway_oidc") is None
    again = browser.post(url, json=back, headers={"Cookie": f"ferryway_oidc={cookie}"})
    assert again.json()["code"] == "oidc_refused"  # the provider's code is spent

    back = idp.approve(depart(browser), "subject-1")
    c.now += timedelta(minutes=10)
    assert browser.post(url, json=back).json()["code"] == "oidc_expired"


def test_a_link_needs_the_session_that_asked_and_a_free_account(
    env: tuple[TestClient, Admin], browser: TestClient, c: Clock, idp: Provider
) -> None:
    client, admin = env
    save(client, c, admin, idp)
    left = client.post("/api/v1/auth/me/oidc", headers=step_up(c, admin.secret)).json()
    back = idp.approve(left["url"], "subject-1")
    cookie = client.cookies.get("ferryway_oidc")
    answer = browser.post(
        "/api/v1/auth/oidc/callback", json=back, headers={"Cookie": f"ferryway_oidc={cookie}"}
    )
    assert answer.status_code == 401  # not signed in: nothing is linked
    assert client.get("/api/v1/auth/me").json()["oidc_linked"] is False


def test_disabled_user_and_provider_that_is_down(
    env: tuple[TestClient, Admin], browser: TestClient, c: Clock, idp: Provider
) -> None:
    client, admin = env
    save(client, c, admin, idp)
    idp.document = {"token_endpoint_auth_methods_supported": ["client_secret_post"]}
    assert link(client, c, admin, idp, "subject-1").status_code == 200
    back = idp.approve(depart(browser), "subject-1")
    idp.server.shutdown()
    idp.server.server_close()
    answer = browser.post("/api/v1/auth/oidc/callback", json=back)
    assert (answer.status_code, answer.json()["code"]) == (502, "oidc_unreachable")
    # Switching it off needs no answer from it.
    off = save(client, c, admin, idp, enabled=False, client_secret=None)
    assert off.status_code == 200, off.text
    assert browser.get("/api/v1/auth/methods").json() == {"oidc": None}


def test_settings_are_checked_with_the_provider(
    env: tuple[TestClient, Admin], c: Clock, idp: Provider
) -> None:
    client, admin = env

    def code(**change: Any) -> str:
        return str(save(client, c, admin, idp, **change).json().get("code"))

    assert code(issuer=idp.issuer.replace("https", "http")) == "oidc_issuer_invalid"
    assert code(ca_pem=None) == "oidc_unreachable"  # not a trusted authority
    assert code(ca_pem="nonsense") == "oidc_ca_invalid"
    assert code(client_secret=None) == "oidc_secret_required"
    assert code(issuer=f"{idp.base}/other") == "oidc_bad_answer"
    idp.document = {"issuer": "https://other.example.test"}
    assert code() == "oidc_issuer_mismatch"
    idp.document = {"token_endpoint": "http://id.example.test/token"}
    assert code() == "oidc_issuer_invalid"
    idp.document = {}
    assert client.get(SETTINGS).json() is None
    typed = save(client, c, admin, idp, issuer=idp.issuer.rstrip("/"))
    assert typed.json()["issuer"] == idp.issuer
    assert save(client, c, admin, idp, client_secret=None, name="Other").status_code == 200


def come_back(browser: TestClient, idp: Provider, subject: str) -> Any:
    back = idp.approve(depart(browser), subject)
    return browser.post("/api/v1/auth/oidc/callback", json=back)


def names(client: TestClient) -> dict[str, dict[str, Any]]:
    return {u["username"]: u for u in client.get("/api/v1/users").json()}


def test_a_new_account_becomes_an_observer(
    env: tuple[TestClient, Admin], browser: TestClient, c: Clock, idp: Provider
) -> None:
    client, admin = env
    assert save(client, c, admin, idp).json()["create_users"] is True
    idp.claims = {"preferred_username": "user-example"}
    answer = come_back(browser, idp, "subject-2")
    assert answer.status_code == 200, answer.text
    assert answer.json()["purpose"] == "enrol"
    user = names(client)["user-example"]
    assert (user["role"], user["oidc_linked"], user["has_password"]) == ("observer", True, False)
    assert names(client)[ADMIN_NAME]["has_password"] is True

    secret = parse_qs(urlsplit(answer.json()["otpauth"]).query)["secret"][0]
    done = browser.post(
        "/api/v1/auth/mfa",
        json={"challenge_id": answer.json()["challenge_id"], "code": c.code(secret)},
    )
    assert done.status_code == 200, done.text
    assert browser.get("/api/v1/auth/me").json()["username"] == "user-example"
    assert browser.get(SETTINGS).status_code == 403

    # Without a password the link is the only way in: nobody can remove it.
    for caller, url, key in (
        (browser, "/api/v1/auth/me/oidc", secret),
        (client, f"/api/v1/users/{user['id']}/oidc", admin.secret),
    ):
        gone = caller.delete(url, headers=step_up(c, key))
        assert (gone.status_code, gone.json()["code"]) == (409, "oidc_only_sign_in")

    # The same account is the same user, also under another name; a disabled one stays out.
    idp.claims = {"preferred_username": "renamed-example"}
    with other_client(client) as other:
        other.headers.update({**CSRF, "Origin": BASE_URL})
        assert come_back(other, idp, "subject-2").json()["purpose"] == "login"
        assert "renamed-example" not in names(client)
        off = client.patch(
            f"/api/v1/users/{user['id']}", json={"disabled": True}, headers=step_up(c, admin.secret)
        )
        assert off.status_code == 200, off.text
        assert come_back(other, idp, "subject-2").json()["code"] == "login_failed"
    assert len(names(client)) == 2


def test_a_taken_name_is_never_linked(
    env: tuple[TestClient, Admin], browser: TestClient, c: Clock, idp: Provider
) -> None:
    client, admin = env
    save(client, c, admin, idp)
    idp.claims = {"preferred_username": ADMIN_NAME.upper()}
    answer = come_back(browser, idp, "subject-2")
    assert (answer.status_code, answer.json()["code"]) == (409, "oidc_username_taken")
    assert client.get("/api/v1/auth/me").json()["oidc_linked"] is False
    assert len(names(client)) == 1


@pytest.mark.parametrize(
    ("claims", "userinfo", "username"),
    [
        ({"email": "user@example.test"}, {}, "user@example.test"),
        ({"name": "Zoë Example"}, {}, "Zoe-Example"),
        ({"preferred_username": "_"}, {}, None),
        ({}, {"sub": "subject-2", "preferred_username": "from-userinfo"}, "from-userinfo"),
        ({}, {"sub": "another", "preferred_username": "from-userinfo"}, None),
        ({}, {}, None),
    ],
    ids=["email", "name", "nothing left", "userinfo", "userinfo of another", "none"],
)
def test_where_the_name_of_a_new_user_comes_from(
    env: tuple[TestClient, Admin],
    browser: TestClient,
    c: Clock,
    idp: Provider,
    claims: dict[str, Any],
    userinfo: dict[str, Any],
    username: str | None,
) -> None:
    client, admin = env
    idp.document = {"userinfo_endpoint": f"{idp.base}/userinfo"}
    save(client, c, admin, idp)
    idp.claims, idp.userinfo = claims, userinfo
    answer = come_back(browser, idp, "subject-2")
    if username is None:
        assert (answer.status_code, answer.json()["code"]) == (422, "oidc_no_username")
        assert len(names(client)) == 1
    else:
        assert answer.status_code == 200, answer.text
        assert username in names(client)
