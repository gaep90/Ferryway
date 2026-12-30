"""TLS material of the agent port, written for the internal proxy (Caddy).

Files in ``{data_dir}/pki/agent-endpoint/`` (directory 0700, shared with the proxy container,
which runs with the same user and group id as the central):

- ``server.pem``: server certificate for the ``agent_host`` setting, followed by the CA
  certificate (the chain agents verify against their pinned CA fingerprint);
- ``server.key``: its private key, mode 0600;
- ``ca.pem``: the CA certificate, the trust pool for node client certificates;
- ``proxy.secret``: random value, mode 0600, that Caddy sends in ``X-Ferryway-Proxy-Auth`` with
  every request it forwards to the internal port; the internal application refuses requests
  without it (:mod:`ferryway_central.agent_api`), so only the proxy can set the client identity
  headers. Created once (:func:`ensure_proxy_secret`); Caddy reads it at request time through
  the ``{file.*}`` placeholder (https://caddyserver.com/docs/conventions#placeholders; read on
  every request and a trailing newline ignored: checked with caddy 2.11.9 in stage 3).

:func:`refresh` rewrites them when they are missing, issued by another CA, for another host,
or within :data:`RENEW_BEFORE` of expiry, then asks Caddy to reload. It runs at startup, at the
end of the setup wizard and every :data:`CHECK_EVERY`. Before the setup wizard has created the
CA, throw-away material is written so that the proxy can start; no agent can use it.

Reload: through Caddy's admin API on a Unix socket in the same directory
(``admin unix//...`` in the Caddyfile). ``GET /config/`` then ``POST /load`` of the same
configuration with ``Cache-Control: must-revalidate``, which forces a reload even though the
configuration is unchanged (https://caddyserver.com/docs/api#post-load); the reload reads the
certificate files again (checked with caddy 2.11.9 in stage 3). Caddy closes proxied
WebSocket connections on reload, so connected agents reconnect once.
"""

import asyncio
import logging
import os
import re
import secrets
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from ferryway_central import settings_store
from ferryway_central.clock import utcnow
from ferryway_central.runtime import Runtime
from ferryway_central.security import pki

log = logging.getLogger(__name__)

SERVER_CERT = "server.pem"
SERVER_KEY = "server.key"
CA_CERT = "ca.pem"
PROXY_SECRET = "proxy.secret"  # noqa: S105 - file name, not a value
_PROXY_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
RENEW_BEFORE = timedelta(days=30)
CHECK_EVERY = timedelta(hours=1)
RELOAD_RETRY_EVERY = timedelta(minutes=1)
BOOTSTRAP_HOST = "localhost"
ADMIN_TIMEOUT = 10.0


def _write_atomic(path: Path, data: bytes, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_files(directory: Path, chain_pem: str, key_pem: bytes, ca_pem: str) -> None:
    """Write the three files atomically (the key first never exists with a wider mode)."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    _write_atomic(directory / SERVER_KEY, key_pem, 0o600)
    _write_atomic(directory / SERVER_CERT, chain_pem.encode("ascii"), 0o644)
    _write_atomic(directory / CA_CERT, ca_pem.encode("ascii"), 0o644)


def ensure_proxy_secret(directory: Path) -> str:
    """The shared secret of the internal proxy, created (mode 0600) when missing or invalid."""
    path = directory / PROXY_SECRET
    try:
        value = path.read_text("ascii").strip()
    except (OSError, ValueError):
        value = ""
    if _PROXY_SECRET_RE.match(value):
        return value
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    _write_atomic(path, value.encode("ascii"), 0o600)
    log.info("internal proxy secret created in %s", directory)
    return value


def _hosts_of(cert: x509.Certificate) -> set[str]:
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    names = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
    return names | {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}


def _expected_hosts(hosts: list[str]) -> set[str]:
    return {str(pki.host_name(host).value).lower() for host in hosts}


def refresh_reason(
    directory: Path, ca: pki.CaMaterial | None, hosts: list[str], now: datetime
) -> str | None:
    """Why the files must be (re)written, or None when they are fine."""
    try:
        server = x509.load_pem_x509_certificate((directory / SERVER_CERT).read_bytes())
        key = serialization.load_pem_private_key(
            (directory / SERVER_KEY).read_bytes(), password=None
        )
        trust = x509.load_pem_x509_certificate((directory / CA_CERT).read_bytes())
    except (OSError, ValueError):
        return "missing"
    if ca is None:
        return None  # throw-away material until the CA exists
    if pki.fingerprint(trust) != ca.fingerprint:
        return "ca"
    if server.issuer != ca.cert.subject:
        return "ca"
    if key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ) != server.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ):
        return "key"
    if _hosts_of(server) != _expected_hosts(hosts):
        return "host"
    if server.not_valid_after_utc - now < RENEW_BEFORE:
        return "expiry"
    return None


async def _load(runtime: Runtime) -> tuple[pki.CaMaterial | None, list[str]]:
    async with runtime.session_factory() as db:
        host = await settings_store.get(db, settings_store.AGENT_HOST)
        public = await settings_store.get(db, settings_store.AGENT_PUBLIC_HOST)
        ca = None
        if runtime.keys is not None:
            ca = await pki.load_ca(db, runtime.keys.db_secrets)
    return ca, list(dict.fromkeys([host or BOOTSTRAP_HOST, *([public] if public else [])]))


async def refresh(runtime: Runtime, now: datetime | None = None) -> bool:
    """Rewrite the files if needed and ask Caddy to reload; True if they were rewritten.

    A reload that failed while the proxy was running (admin API error or timeout) leaves
    ``runtime.proxy_reload_pending`` set: the next call retries the reload even when the files
    need no change (:func:`maintain` calls again after :data:`RELOAD_RETRY_EVERY`)."""
    now = now or utcnow()
    directory = runtime.settings.agent_endpoint_dir
    ca, hosts = await _load(runtime)
    reason = refresh_reason(directory, ca, hosts, now)
    if reason is None:
        if runtime.proxy_reload_pending:
            log.info("retrying the proxy reload")
            await _reload(runtime)
        return False
    if ca is None:
        issuer = pki.create_ca(now)
        hosts = [BOOTSTRAP_HOST]
    else:
        issuer = ca
    issued = pki.issue_server_cert(issuer, hosts, now=now)
    assert issued.key_pem is not None
    await asyncio.to_thread(
        write_files, directory, issued.cert_pem + issuer.cert_pem, issued.key_pem, issuer.cert_pem
    )
    log.info(
        "agent port certificate written for %s, valid until %s (%s)%s",
        ", ".join(hosts),
        issued.not_after.date().isoformat(),
        reason,
        "" if ca is not None else "; temporary until the setup wizard is completed",
    )
    await _reload(runtime)
    return True


async def _reload(runtime: Runtime) -> None:
    socket_path = runtime.settings.caddy_admin_socket
    if socket_path is None:
        runtime.proxy_reload_pending = False
        return
    if not socket_path.exists():
        # Proxy not started yet: it reads the files when it starts (reload_caddy logs this).
        await reload_caddy(socket_path)
        runtime.proxy_reload_pending = False
        return
    runtime.proxy_reload_pending = not await reload_caddy(socket_path)


async def maintain(runtime: Runtime, every: timedelta = CHECK_EVERY) -> None:
    """Run :func:`refresh` every ``every`` (as a task), or every :data:`RELOAD_RETRY_EVERY`
    while a proxy reload is pending; errors are logged."""
    while True:
        wait = RELOAD_RETRY_EVERY if runtime.proxy_reload_pending else every
        await asyncio.sleep(min(wait, every).total_seconds())
        try:
            await refresh(runtime)
        except Exception:
            log.exception("could not refresh the agent port certificate")


# --- Caddy admin API over a Unix socket -------------------------------------------------


class AdminApiError(Exception):
    pass


def _dechunk(body: bytes) -> bytes:
    out = bytearray()
    while True:
        line, sep, rest = body.partition(b"\r\n")
        if not sep:
            raise AdminApiError("truncated chunked response")
        size = int(line.split(b";")[0].strip() or b"0", 16)
        if size == 0:
            return bytes(out)
        out += rest[:size]
        body = rest[size + 2 :]


async def admin_request(
    socket_path: Path,
    method: str,
    path: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    """Minimal HTTP/1.1 request to Caddy's admin socket; returns status and body."""
    async with asyncio.timeout(ADMIN_TIMEOUT):
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        try:
            head = {
                "Host": "localhost",
                "Content-Length": str(len(body)),
                "Connection": "close",
                **(headers or {}),
            }
            request = f"{method} {path} HTTP/1.1\r\n" + "".join(
                f"{k}: {v}\r\n" for k, v in head.items()
            )
            writer.write(request.encode("ascii") + b"\r\n" + body)
            await writer.drain()
            data = await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
    header_block, _, payload = data.partition(b"\r\n\r\n")
    lines = header_block.split(b"\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        raise AdminApiError("malformed response") from None
    if any(line.lower() == b"transfer-encoding: chunked" for line in lines[1:]):
        payload = _dechunk(payload)
    return status, payload


async def reload_caddy(socket_path: Path) -> bool:
    """Force Caddy to reload its current configuration (and so the certificate files)."""
    if not socket_path.exists():
        log.info(
            "the proxy admin socket %s does not exist (proxy not started yet?): the proxy "
            "loads the new agent port certificate when it starts",
            socket_path,
        )
        return False
    try:
        status, config = await admin_request(socket_path, "GET", "/config/")
        if status != 200:
            raise AdminApiError(f"GET /config/ answered {status}")
        status, _ = await admin_request(
            socket_path,
            "POST",
            "/load",
            config,
            {"Content-Type": "application/json", "Cache-Control": "must-revalidate"},
        )
        if status != 200:
            raise AdminApiError(f"POST /load answered {status}")
    except (OSError, TimeoutError, AdminApiError) as err:
        log.warning(
            "could not reload the proxy through %s (%s): restart the proxy (caddy) so that it "
            "loads the new agent port certificate",
            socket_path,
            err,
        )
        return False
    log.info("proxy reloaded with the new agent port certificate")
    return True
