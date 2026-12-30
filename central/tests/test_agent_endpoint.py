"""Agent port TLS files for the internal proxy, and the Caddy reload through its admin socket."""

import asyncio
import json
import logging
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from fastapi.testclient import TestClient

from ferryway_central import agent_endpoint, settings_store
from ferryway_central.config import Settings
from ferryway_central.security import pki
from tests.helpers import Clock, complete_setup, install_clock, running


@dataclass
class FakeCaddy:
    """Minimal stand-in for Caddy's admin API on a Unix socket."""

    requests: list[tuple[str, str, dict[str, str], bytes]] = field(default_factory=list)
    config: bytes = b'{"apps":{"http":{}}}'
    server: asyncio.AbstractServer | None = None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        method, path, _ = lines[0].split(" ")
        headers = dict(line.split(": ", 1) for line in lines[1:] if line)
        body = await reader.readexactly(int(headers.get("Content-Length", "0")))
        self.requests.append((method, path, headers, body))
        if method == "GET":  # chunked, as Go's net/http may answer
            chunk = self.config
            payload = f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n0\r\n\r\n"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n" + payload
            )
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    async def start(self, path: Path) -> None:
        self.server = await asyncio.start_unix_server(self.handle, str(path))

    async def stop(self) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def started(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, str | None, Settings]]:
    caplog.set_level(logging.INFO)
    settings = Settings(
        data_dir=tmp_path / "data",
        database_url=database_url,
        caddy_admin_socket=tmp_path / "caddy.sock",
    )
    with running(settings, caplog) as (client, code):
        yield client, code, settings


def _files(settings: Settings) -> tuple[x509.Certificate, x509.Certificate, Path]:
    d = settings.agent_endpoint_dir
    chain = x509.load_pem_x509_certificates((d / "server.pem").read_bytes())
    trust = x509.load_pem_x509_certificate((d / "ca.pem").read_bytes())
    assert len(chain) == 2 and pki.fingerprint(chain[1]) == pki.fingerprint(trust)
    return chain[0], trust, d


def _refresh(client: TestClient, **kw: Any) -> bool:
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    assert client.portal is not None
    result: bool = client.portal.call(lambda: agent_endpoint.refresh(runtime, **kw))
    return result


def test_files_before_and_after_setup(
    started: tuple[TestClient, str | None, Settings], c: Clock
) -> None:
    client, code, settings = started
    # Before setup: throw-away material so the proxy can start.
    server, trust, d = _files(settings)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE((d / "server.key").stat().st_mode) == 0o600
    assert server.subject.rfc4514_string() == "CN=localhost"
    temporary = pki.fingerprint(trust)
    assert _refresh(client) is False  # kept until the CA exists
    fake = FakeCaddy()
    assert client.portal is not None
    client.portal.call(fake.start, settings.caddy_admin_socket)
    try:
        complete_setup(client, code, c)
        server, trust, _ = _files(settings)
        assert pki.fingerprint(trust) != temporary
        ca_fp = client.portal.call(_ca_fingerprint, client)
        assert pki.fingerprint(trust) == ca_fp
        san = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert san.get_values_for_type(x509.DNSName) == ["central.example.test"]
        server.verify_directly_issued_by(trust)
        assert [(m, p) for m, p, _, _ in fake.requests] == [("GET", "/config/"), ("POST", "/load")]
        load = fake.requests[1]
        assert load[2]["Cache-Control"] == "must-revalidate"
        assert load[2]["Content-Type"] == "application/json"
        assert json.loads(load[3]) == json.loads(fake.config)
        # Nothing to do now; near expiry or another host: rewritten.
        assert _refresh(client) is False
        c.advance(days=61)
        assert _refresh(client) is True
        assert _refresh(client) is False
        client.portal.call(_set_host, client, "192.0.2.10")
        assert _refresh(client) is True
        server, _, _ = _files(settings)
        san = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == ["192.0.2.10"]
        assert len(fake.requests) == 6
    finally:
        client.portal.call(fake.stop)
    # Proxy gone: the files are still written, the reload is skipped with a warning.
    (settings.agent_endpoint_dir / "server.key").unlink()
    assert _refresh(client) is True


async def _ca_fingerprint(client: TestClient) -> str:
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    async with runtime.session_factory() as db:
        ca = await pki.load_ca(db, runtime.keys.db_secrets)
    assert ca is not None
    return ca.fingerprint


async def _set_host(client: TestClient, host: str) -> None:
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    async with runtime.session_factory() as db:
        await settings_store.set_value(db, settings_store.AGENT_HOST, host)
        await db.commit()


def test_refresh_reason(tmp_path: Path) -> None:
    ca = pki.create_ca()
    now = ca.cert.not_valid_before_utc + timedelta(minutes=10)
    d = tmp_path / "endpoint"
    assert agent_endpoint.refresh_reason(d, ca, ["central.example.test"], now) == "missing"
    issued = pki.issue_server_cert(ca, ["central.example.test"], now=now)
    assert issued.key_pem is not None
    agent_endpoint.write_files(d, issued.cert_pem + ca.cert_pem, issued.key_pem, ca.cert_pem)
    assert agent_endpoint.refresh_reason(d, ca, ["central.example.test"], now) is None
    assert agent_endpoint.refresh_reason(d, ca, ["Central.Example.Test"], now) is None
    assert agent_endpoint.refresh_reason(d, ca, ["other.example.test"], now) == "host"
    assert agent_endpoint.refresh_reason(d, pki.create_ca(), ["central.example.test"], now) == "ca"
    later = now + timedelta(days=61)
    assert agent_endpoint.refresh_reason(d, ca, ["central.example.test"], later) == "expiry"
    other = pki.issue_server_cert(ca, ["central.example.test"], now=now)
    assert other.key_pem is not None
    (d / "server.key").write_bytes(other.key_pem)
    assert agent_endpoint.refresh_reason(d, ca, ["central.example.test"], now) == "key"


async def test_reload_without_proxy(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert await agent_endpoint.reload_caddy(tmp_path / "missing.sock") is False
    stale = tmp_path / "stale.sock"
    stale.write_text("")
    caplog.set_level(logging.WARNING)
    assert await agent_endpoint.reload_caddy(stale) is False
    assert "restart the proxy" in caplog.text


def test_failed_reload_is_retried(
    started: tuple[TestClient, str | None, Settings], c: Clock
) -> None:
    client, code, settings = started
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    socket_path = settings.caddy_admin_socket
    assert socket_path is not None and client.portal is not None
    socket_path.write_text("")  # a proxy that does not answer its admin socket
    complete_setup(client, code, c)
    assert runtime.proxy_reload_pending is True
    assert _refresh(client) is False  # files are fine; the reload is retried and fails again
    assert runtime.proxy_reload_pending is True
    socket_path.unlink()
    fake = FakeCaddy()
    client.portal.call(fake.start, socket_path)
    try:
        assert _refresh(client) is False
        assert runtime.proxy_reload_pending is False
        assert [(m, p) for m, p, _, _ in fake.requests] == [("GET", "/config/"), ("POST", "/load")]
        assert _refresh(client) is False
        assert len(fake.requests) == 2  # nothing pending any more
    finally:
        client.portal.call(fake.stop)


def test_proxy_secret_file(tmp_path: Path) -> None:
    d = tmp_path / "endpoint"
    first = agent_endpoint.ensure_proxy_secret(d)
    assert len(first) == 43 and stat.S_IMODE((d / "proxy.secret").stat().st_mode) == 0o600
    assert agent_endpoint.ensure_proxy_secret(d) == first
    (d / "proxy.secret").write_text("short")
    assert agent_endpoint.ensure_proxy_secret(d) != first
