"""Email channels (phase 3): sending through a small local SMTP server, in clear, with STARTTLS
and with TLS; the API, its write-only password and the stored-password rule."""

import asyncio
import base64
import datetime as dt
import ipaddress
import logging
import socketserver
import ssl
import threading
from collections.abc import Callable, Iterator
from email import message_from_bytes, policy
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from ferryway_central.notify.channels import EmailConfig
from ferryway_central.notify.senders import Message, Sender
from tests.helpers import Admin
from tests.test_alerts_api import c, env  # noqa: F401 - fixtures

PASSWORD = "test-only-smtp-password-77"  # noqa: S105 - fake test value
USER = "backup@example.test"
TO = "admin@example.test"
CHANNELS = "/api/v1/alerts/channels"


class Mailbox(socketserver.ThreadingTCPServer):
    """Accepts one user; records what it takes. ``refuse`` lists the recipients it refuses."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_context: ssl.SSLContext, *, tls: bool, starttls: bool) -> None:
        super().__init__(("127.0.0.1", 0), _Session)
        self.server_context, self.tls, self.starttls = server_context, tls, starttls
        self.refuse: set[str] = set()
        self.silent = False
        self.drop_quit = False
        self.mails: list[tuple[bool, list[str], bytes]] = []  # encrypted, recipients, message
        self.lines: list[bytes] = []
        self.release = threading.Event()

    @property
    def port(self) -> int:
        return int(self.server_address[1])


class _Session(socketserver.BaseRequestHandler):
    server: Mailbox

    def say(self, text: str) -> None:
        self.sock.sendall(text.encode() + b"\r\n")

    def handle(self) -> None:
        self.sock = self.request
        self.encrypted = False
        try:
            if self.server.silent:
                self.server.release.wait(20)
                return
            if self.server.tls:
                self.secure()
            self.talk()
        except OSError:
            return
        finally:
            self.sock.close()

    def secure(self) -> None:
        self.sock = self.server.server_context.wrap_socket(self.sock, server_side=True)
        self.encrypted = True

    def talk(self) -> None:
        self.say("220 mail.example.test")
        stream = self.sock.makefile("rb")
        to: list[str] = []
        while line := stream.readline():
            self.server.lines.append(line)
            verb = line.strip().upper()
            if verb.startswith(b"EHLO"):
                if self.server.starttls and not self.encrypted:
                    self.say("250-mail.example.test")
                    self.say("250 STARTTLS")
                else:
                    self.say("250-mail.example.test")
                    self.say("250 AUTH PLAIN")
            elif verb == b"STARTTLS":
                self.say("220 go")
                self.secure()
                stream = self.sock.makefile("rb")
            elif verb.startswith(b"AUTH PLAIN"):
                given = base64.b64decode(line.split()[2]).split(b"\0")[1:]
                good = given == [USER.encode(), PASSWORD.encode()]
                self.say("235 ok" if good else f"535 no such user {USER}")
            elif verb.startswith(b"MAIL"):
                self.say("250 ok")
            elif verb.startswith(b"RCPT"):
                address = line.decode().split("<")[1].split(">")[0]
                if address in self.server.refuse:
                    self.say("550 unknown")
                else:
                    to.append(address)
                    self.say("250 ok")
            elif verb == b"DATA":
                self.say("354 go on")
                body = b""
                while (part := stream.readline()) != b".\r\n":
                    body += part
                self.server.mails.append((self.encrypted, to, body))
                self.say("250 taken")
            elif verb == b"QUIT":
                if not self.server.drop_quit:
                    self.say("221 bye")
                return
            else:
                self.say("250 ok")


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Contexts of the server and of a client that trusts it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail.example.test")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path_factory.mktemp("smtp") / "server.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(pem)
    client = ssl.create_default_context()
    client.load_verify_locations(cadata=cert.public_bytes(serialization.Encoding.PEM).decode())
    return server, client


Start = Callable[..., Mailbox]


@pytest.fixture
def mailbox(tls: tuple[ssl.SSLContext, ssl.SSLContext]) -> Iterator[Start]:
    started: list[Mailbox] = []

    def start(*, tls_on: bool = False, starttls: bool = False) -> Mailbox:
        box = Mailbox(tls[0], tls=tls_on, starttls=starttls)
        threading.Thread(target=box.serve_forever, kwargs={"poll_interval": 0.05}).start()
        started.append(box)
        return box

    yield start
    for box in started:
        box.release.set()
        box.shutdown()
        box.server_close()


def config(box: Mailbox, security: str, **extra: Any) -> EmailConfig:
    login = {} if security == "none" else {"username": USER, "password": PASSWORD}
    return EmailConfig.model_validate(
        {
            "host": "127.0.0.1",
            "port": box.port,
            "security": security,
            "sender": "ferryway@example.test",
            "recipients": [TO],
            **login,
            **extra,
        }
    )


def message(state: str = "open") -> Message:
    text = "Critica · Backup non riuscito: perché\nseconda riga"
    return Message("backup_failed", "high", state, "title", text)


def send(sender: Sender, cfg: EmailConfig, state: str = "open") -> str | None:
    result = asyncio.run(sender.send(cfg, message(state)))
    assert result.ok is (result.error is None)
    return result.error


@pytest.mark.parametrize("security", ["starttls", "tls"])
def test_sends_encrypted_with_a_login(
    mailbox: Start, tls: tuple[ssl.SSLContext, ssl.SSLContext], security: str
) -> None:
    box = mailbox(tls_on=security == "tls", starttls=security == "starttls")
    assert send(Sender(smtp_context=tls[1]), config(box, security)) is None
    [(encrypted, to, raw)] = box.mails
    assert encrypted and to == [TO]
    mail = message_from_bytes(raw, policy=policy.default)
    assert mail["Subject"] == "[Ferryway] Critica · Backup non riuscito: perché"
    assert mail["To"] == TO and mail["Auto-Submitted"] == "auto-generated"
    assert mail["Message-ID"].endswith("@example.test>") and mail["Date"]
    body = mail.get_content()
    assert body.splitlines() == message().text.splitlines()
    assert box.lines[0].strip().lower() == b"ehlo example.test"


def test_never_falls_back_to_clear_text(mailbox: Start) -> None:
    box = mailbox()
    assert send(Sender(), config(box, "starttls")) == "smtp_no_tls"
    assert not box.mails and not any(line.startswith(b"AUTH") for line in box.lines)


@pytest.mark.parametrize("security", ["starttls", "tls"])
def test_untrusted_certificate(mailbox: Start, security: str) -> None:
    box = mailbox(tls_on=security == "tls", starttls=security == "starttls")
    assert send(Sender(), config(box, security)) == "tls"
    assert not box.mails


def test_failures_are_fixed_codes(
    mailbox: Start,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    trusted = Sender(smtp_context=tls[1])
    box = mailbox(starttls=True)
    assert send(trusted, config(box, "starttls", password=PASSWORD[:-1])) == "smtp_auth"
    box.refuse = {TO}
    assert send(trusted, config(box, "starttls")) == "smtp_recipient"
    closed = config(box, "none").model_copy(update={"port": 1})
    assert send(Sender(), closed) == "unreachable"
    assert PASSWORD not in caplog.text and "no such user" not in caplog.text


def test_one_refused_recipient_does_not_repeat_the_message(mailbox: Start) -> None:
    box = mailbox()
    box.refuse = {TO}
    cfg = config(box, "none", recipients=[TO, "second@example.test"])
    assert send(Sender(), cfg) is None
    assert send(Sender(), cfg, "test") == "smtp_recipient"
    assert box.mails[0][1] == ["second@example.test"]


def test_a_lost_goodbye_is_not_a_failure(mailbox: Start) -> None:
    box = mailbox()
    box.drop_quit = True
    assert send(Sender(), config(box, "none")) is None
    assert len(box.mails) == 1


def test_a_silent_server_does_not_hold_the_worker(mailbox: Start) -> None:
    box = mailbox()
    box.silent = True
    assert send(Sender(timeout=0.5, deadline=5), config(box, "none")) == "timeout"


# --- API -------------------------------------------------------------------------------------


def body(**extra: Any) -> dict[str, Any]:
    return {
        "host": "mail.example.test",
        "security": "starttls",
        "username": USER,
        "password": PASSWORD,
        "sender": "ferryway@example.test",
        "recipients": [TO],
        **extra,
    }


def create(client: TestClient, **extra: Any) -> Any:
    data = {"kind": "email", "name": "mail-example", "email": body(**extra)}
    return client.post(CHANNELS, json=data)


def test_channel_and_its_write_only_password(
    env: tuple[TestClient, Admin],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = env
    r = create(client)
    assert r.status_code == 201, r.text
    assert r.json()["summary"] == {
        "host": "mail.example.test",
        "port": 587,
        "security": "starttls",
        "username": USER,
        "password_set": True,
        "sender": "ferryway@example.test",
        "recipients": [TO],
    }
    url = f"{CHANNELS}/{r.json()['id']}"
    kept = body(recipients=[TO, "second@example.test"], password=None)
    r = client.patch(url, json={"email": kept})
    assert r.status_code == 200 and r.json()["summary"]["password_set"] is True, r.text
    for change in (
        {"host": "other.example.test"},
        {"port": 2525},
        {"security": "tls"},
        {"username": "other@example.test"},
    ):
        r = client.patch(url, json={"email": {**kept, **change}})
        assert r.json().get("code") == "secrets_required", (change, r.text)
    r = client.patch(url, json={"email": {**kept, "username": None}})
    assert r.json()["summary"]["password_set"] is False
    r = client.patch(url, json={"email": kept})
    assert r.json()["code"] == "secret_missing"
    assert PASSWORD not in client.get(CHANNELS).text + caplog.text


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"security": "none"}, "password_in_clear"),
        ({"password": None}, "secret_missing"),
        ({"password": "perché-example"}, "channel_invalid"),
        ({"sender": "ferryway"}, "address_invalid"),
        ({"sender": "a@example.test\r\nBcc: b@example.test"}, "address_invalid"),
        ({"recipients": [TO, "Admin <a@example.test>"]}, "address_invalid"),
        ({"recipients": [TO, TO.upper()]}, "channel_invalid"),
        ({"host": "mail example"}, "channel_invalid"),
    ],
)
def test_validation(
    env: tuple[TestClient, Admin],  # noqa: F811
    change: dict[str, Any],
    code: str,
) -> None:
    client, _ = env
    r = create(client, **change)
    assert (r.status_code, r.json()["code"]) == (422, code), r.text


def test_fields_of_another_kind_are_refused(
    env: tuple[TestClient, Admin],  # noqa: F811
) -> None:
    client, _ = env
    data = {"kind": "webhook", "name": "x", "email": body()}
    assert client.post(CHANNELS, json=data).json()["code"] == "channel_invalid"


def test_the_channel_sends_a_test(
    env: tuple[TestClient, Admin],  # noqa: F811
    mailbox: Start,
    tmp_path: Path,
) -> None:
    client, _ = env
    box = mailbox()
    data = body(host="127.0.0.1", port=box.port, security="none", username=None, password=None)
    r = client.post(CHANNELS, json={"kind": "email", "name": "relay-example", "email": data})
    r = client.post(f"{CHANNELS}/{r.json()['id']}/test")
    assert r.json() == {"ok": True, "error": None}
    assert len(box.mails) == 1
