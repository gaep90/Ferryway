"""Client of the Portainer API (``httpx2``, header ``X-API-Key``, 10 s timeout).

Behaviour pinned by the stage 4 checks (``spikes/stage4/REPORT.md``) on Portainer CE 2.39.9
and 2.45.5:

- ``GET /api/status`` -> ``Version``; ``GET /api/endpoints`` (K9): only ``Id``, ``Name``,
  ``Type``, ``URL``, ``Status`` and ``Agent.Version`` are read; the items also carry
  ``EdgeKey`` and ``AzureCredentials``, so responses are never logged. ``Type`` 1 (Docker API
  or socket), 2 (Portainer Agent on Docker) and 4 (Edge Agent on Docker) are supported; the
  others are listed as not supported and never called. ``Status`` 1 is up, 2 down.
- Edge Agent (30 Dec, CE 2.39.9 and 2.45.5): ``Status`` stays 1 with the agent stopped, only
  ``Heartbeat`` tells. The Docker proxy works as for the other types; Portainer opens the tunnel
  at the agent's next check-in and answers 500 after 10 s without one. In asynchronous mode
  (``Edge.AsyncMode``) there is no tunnel, so it is not supported.
- Edge Stacks are not in ``/api/stacks``: ``GET /api/edge_stacks/{id}`` and ``.../file``. The
  project is ``edge_<name>`` and its ``working_dir`` ``/tmp/edge_stacks/<id>`` is a folder inside
  the Edge Agent's container, so the node has no file to read.
- ``GET /api/endpoints/{id}/docker/info`` -> ``ID``, the engine ID (stage 0 C5; K9: through the
  Portainer Agent too).
- ``GET /api/stacks?filters={"EndpointID":<id>}`` and ``GET /api/stacks/{id}`` (K3), ``GET
  /api/stacks/{id}/file`` -> ``StackFileContent`` (C5; K10: also git stacks). ``GitConfig``
  keeps ``URL`` without user-info, ``ReferenceName``, ``ConfigFilePath``, ``ConfigHash``,
  ``TLSSkipVerify``; ``Authentication`` is dropped and user-info cut from the URL as soon as
  the record is parsed (K10: 2.39.9 returns credentials written into the URL).
- Agent installation (E3, K9): pull with ``fromImage=<repo>&tag=<tag>`` or
  ``fromImage=<repo>@sha256:<hex>``; any status but 200 fails, and an ``error`` entry in the
  progress stream fails too. Container create 409 -> an agent container exists. ``start``
  answers 400 through Portainer Agent 2.39.x whatever the body: ``restart?t=0`` starts a created
  container instead. ``DELETE .../containers/{id}?force=true&v=true`` keeps named volumes, so
  the state volume has its own ``DELETE .../volumes/{name}``.

TLS (K11), one of three modes: system CAs with host name check; the administrator's CA
(``ca_pem``) with host name check; or the certificate Portainer presented (``pinned_cert_pem``)
as the only trust anchor with the host name check off (Portainer's generated certificate has
SAN ``localhost``/``0.0.0.0`` only). A different certificate is refused in the handshake, before
any request and so before the key is sent. ``http://`` only when the instance allows it.

Error messages are short and fixed: never a response body, never the key.
"""

import asyncio
import contextlib
import hashlib
import json
import re
import ssl
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, BinaryIO
from urllib.parse import urlsplit, urlunsplit

import httpx2 as httpx
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtensionOID

TIMEOUT = 10.0
PULL_TIMEOUT = 600.0
"""Reading the image pull progress can take minutes on a slow registry."""
MAX_BODY = 8 * 1024 * 1024
BACKUP_CHUNK = 1024 * 1024
TYPE_EDGE = 4
SUPPORTED_TYPES = (1, 2, TYPE_EDGE)
EDGE_TIMEOUT = 20.0
EDGE_WAIT = 60
"""Seconds at most for the tunnel of an Edge Agent that checks in seldom."""
TYPE_NAMES = {
    1: "docker",
    2: "agent",
    3: "azure",
    4: "edge_docker",
    5: "kubernetes",
    6: "agent_kubernetes",
    7: "edge_kubernetes",
}
STATUS_UP = 1
STATUS_DOWN = 2
STACK_TYPE_COMPOSE = 2
SUPPORTED_VERSIONS = ("2.39.", "2.45.")
"""Versions checked in stage 4; others work with a warning."""


_NO_IMAGE = re.compile(
    r"error from registry|pull access denied|manifest unknown|manifest for .{1,300} not found"
    r"|no basic auth credentials|failed to resolve reference|toomanyrequests",
    re.IGNORECASE,
)
"""What Docker says when it cannot download an image, in Portainer's ``details``."""


class PortainerError(Exception):
    """A failed call. ``code`` is stable; the message is safe to show and log."""

    def __init__(self, message: str, *, code: str, status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class UrlError(PortainerError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="url_invalid", status=422)


class BackupWindow:
    """The backups of one instance's configuration, for its readers: 2.39 closes its database
    during the copy, and a read with a valid key then gets 401 or 500 (phase 2 Portainer design,
    2.1). Such an answer says nothing, so it is asked again once the backup has ended."""

    def __init__(self) -> None:
        self._started = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def running(self) -> bool:
        return not self._idle.is_set()

    @contextlib.contextmanager
    def open(self) -> Iterator[None]:
        """Around the call to Portainer; one at a time (``PortainerSync.write_lock``)."""
        self._started += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._idle.set()

    def mark(self) -> int:
        """Taken before a read, for :meth:`met`."""
        return self._started - 1 if self.running else self._started

    async def met(self, mark: int) -> bool:
        """Whether a backup ran at any moment since ``mark``; returns once none runs."""
        await self._idle.wait()
        return self._started > mark

    async def wait_idle(self) -> None:
        await self._idle.wait()


READ_REPEATS = 3
"""How often a read is asked again because a backup ran meanwhile."""


def check_url(url: str, *, allow_http: bool) -> str:
    """Normalised base URL: ``https://`` (``http://`` only with ``allow_http``), a host, no
    user-info, query or fragment; no trailing slash."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise UrlError("the address is not a valid URL") from None
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise UrlError("the address must start with https:// and name a host")
    if parts.scheme == "http" and not allow_http:
        raise UrlError("plain http:// sends the API key unencrypted; allow it explicitly")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UrlError("the address must not contain a user name or password")
    if parts.query or parts.fragment:
        raise UrlError("the address must not contain a query or a fragment")
    del port
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def strip_userinfo(url: str) -> tuple[str, bool]:
    """``url`` without user-info, and whether it had one."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "", bool(url)
    if "@" not in parts.netloc:
        return url, False
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment)), True


# --- certificates ------------------------------------------------------------------------


@dataclass(frozen=True)
class CertificateInfo:
    sha256: str
    subject: str
    san: list[str]
    not_after: datetime
    pem: str


def certificate_info(pem: str) -> CertificateInfo:
    """Fingerprint (SHA-256 of the DER, lower-case hex), subject, SAN and expiry of ``pem``;
    :class:`PortainerError` when it is not one PEM certificate."""
    try:
        cert = x509.load_pem_x509_certificate(pem.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise PortainerError(
            "not a PEM certificate", code="certificate_invalid", status=422
        ) from None
    der = cert.public_bytes(serialization.Encoding.DER)
    try:
        ext = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
        san = [str(name.value) for name in ext.value]  # type: ignore[attr-defined]
    except x509.ExtensionNotFound:
        san = []
    return CertificateInfo(
        sha256=hashlib.sha256(der).hexdigest(),
        subject=cert.subject.rfc4514_string(),
        san=san,
        not_after=cert.not_valid_after_utc,
        pem=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
    )


def ssl_context(*, pinned_cert_pem: str | None, ca_pem: str | None) -> ssl.SSLContext:
    """Client TLS context for one of the three modes (module docstring)."""
    if pinned_cert_pem:
        ctx = ssl.create_default_context(cadata=pinned_cert_pem)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx
    if ca_pem:
        return ssl.create_default_context(cadata=ca_pem)
    return ssl.create_default_context()


async def presented_certificate(url: str, timeout: float = TIMEOUT) -> CertificateInfo:
    """The certificate an ``https://`` address presents. Only the TLS handshake happens: no
    request and no key is sent, nothing is trusted or stored."""
    base = check_url(url, allow_http=False)
    parts = urlsplit(base)
    if parts.scheme != "https":
        raise UrlError("only an https:// address presents a certificate")
    host = parts.hostname or ""
    port = parts.port or 443
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(
                host, port, ssl=ctx, server_hostname=host
            )
    except (OSError, TimeoutError, ssl.SSLError):
        raise PortainerError(
            "the address could not be reached over TLS", code="unreachable"
        ) from None
    try:
        ssl_object = writer.get_extra_info("ssl_object")
        der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
    finally:
        writer.close()
        with contextlib.suppress(OSError, ssl.SSLError):
            await writer.wait_closed()
    del reader
    if not der:
        raise PortainerError("the address presented no certificate", code="certificate_invalid")
    return certificate_info(ssl.DER_cert_to_PEM_cert(der))


@dataclass(frozen=True)
class FoundAddress:
    url: str
    """With ``https://``, or ``http://`` when only that answered."""
    certificate: CertificateInfo | None
    """The certificate of an ``https://`` address that no public authority vouches for."""


async def find_address(address: str, timeout: float = 5.0) -> FoundAddress:
    """The full address of a Portainer given as ``host`` or ``host:port``: ``https://`` first,
    then ``http://``. No key is sent: only a TLS handshake, then one request without
    credentials."""
    address = address.strip()
    if "://" in address:
        raise UrlError("the address already says how to connect")
    secure = check_url(f"https://{address}", allow_http=False)
    try:
        certificate = await presented_certificate(secure, timeout)
    except PortainerError as err:
        if err.code != "unreachable":
            raise
    else:
        trusted = await _publicly_trusted(secure, timeout)
        return FoundAddress(secure, None if trusted else certificate)
    plain = check_url(f"http://{address}", allow_http=True)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as http:
            await http.get(f"{plain}/api/status")
    except httpx.HTTPError:
        raise PortainerError(
            "the address answers neither over HTTPS nor over HTTP", code="unreachable"
        ) from None
    return FoundAddress(plain, None)


async def _publicly_trusted(url: str, timeout: float) -> bool:
    parts = urlsplit(url)
    try:
        async with asyncio.timeout(timeout):
            _reader, writer = await asyncio.open_connection(
                parts.hostname, parts.port or 443, ssl=ssl.create_default_context()
            )
    except (OSError, TimeoutError, ssl.SSLError):
        return False
    writer.close()
    with contextlib.suppress(OSError, ssl.SSLError):
        await writer.wait_closed()
    return True


# --- parsed records ------------------------------------------------------------------------


@dataclass(frozen=True)
class Environment:
    id: int
    name: str
    type: int
    status: int
    url: str
    agent_version: str
    edge_async: bool = False
    checkin_seconds: int = 0

    @property
    def supported(self) -> bool:
        return self.type in SUPPORTED_TYPES and not self.edge_async


@dataclass(frozen=True)
class GitSource:
    url: str
    reference_name: str
    config_file_path: str
    config_hash: str
    tls_skip_verify: bool
    has_authentication: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "reference_name": self.reference_name,
            "config_file_path": self.config_file_path,
            "config_hash": self.config_hash,
            "tls_skip_verify": self.tls_skip_verify,
            "has_authentication": self.has_authentication,
        }


@dataclass(frozen=True)
class PortainerStack:
    id: int
    name: str
    type: int
    endpoint_id: int
    project_path: str
    entry_point: str
    env: list[tuple[str, str]] = field(repr=False)
    additional_files: list[str]
    git: GitSource | None
    status: int = 0
    """Portainer's ``Status``: 1 active, 2 inactive; 2.45 also answers 3 while a new stack is
    still deploying (``POST /api/stacks/create/...`` returns before ``compose up`` ends) and 4
    when that deployment failed."""
    webhook: bool = False
    polling: bool = False
    """Automatic Git updates (``AutoUpdate``). The webhook's id is never kept here."""
    access: bool = False
    """Somebody besides the administrators has access (``ResourceControl``)."""


@dataclass(frozen=True)
class RawStack:
    """A stack with its record as Portainer sent it, for the calls that write everything they
    are given. It holds the environment values, the Git login's user and the webhook's id: in
    memory only, never logged."""

    stack: PortainerStack
    raw: dict[str, Any] = field(repr=False)

    @property
    def auto_update(self) -> dict[str, Any] | None:
        value = self.raw.get("AutoUpdate")
        return dict(value) if isinstance(value, dict) else None

    @property
    def git_source_id(self) -> int:
        """The Git source of the stack (2.44 and later), 0 when Portainer has none."""
        return _int(self.raw.get("GitSourceId"))


STACK_ACTIVE = 1
STACK_INACTIVE = 2
STACK_DEPLOYING = 3
STACK_DEPLOY_FAILED = 4


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def parse_environment(raw: Any) -> Environment | None:
    if not isinstance(raw, dict) or not _int(raw.get("Id")):
        return None
    agent = raw.get("Agent")
    edge = raw.get("Edge")
    status = _int(raw.get("Status"))
    if _int(raw.get("Type")) == TYPE_EDGE:
        status = STATUS_UP if raw.get("Heartbeat") is True else STATUS_DOWN
    return Environment(
        id=_int(raw.get("Id")),
        name=_str(raw.get("Name"))[:255],
        type=_int(raw.get("Type")),
        status=status,
        url=strip_userinfo(_str(raw.get("URL")))[0][:512],
        agent_version=_str(agent.get("Version"))[:64] if isinstance(agent, dict) else "",
        edge_async=isinstance(edge, dict) and edge.get("AsyncMode") is True,
        checkin_seconds=_int(raw.get("EdgeCheckinInterval")),
    )


def parse_git(raw: Any) -> GitSource | None:
    """``GitConfig`` without ``Authentication`` and without URL user-info (K10)."""
    if not isinstance(raw, dict):
        return None
    url, had_userinfo = strip_userinfo(_str(raw.get("URL")))
    auth = raw.get("Authentication")
    return GitSource(
        url=url,
        reference_name=_str(raw.get("ReferenceName")),
        config_file_path=_str(raw.get("ConfigFilePath")),
        config_hash=_str(raw.get("ConfigHash")),
        tls_skip_verify=raw.get("TLSSkipVerify") is True,
        has_authentication=had_userinfo or bool(auth),
    )


def parse_stack(raw: Any) -> PortainerStack | None:
    if not isinstance(raw, dict) or not _int(raw.get("Id")):
        return None
    env: list[tuple[str, str]] = []
    for item in raw.get("Env") or []:
        if isinstance(item, dict):
            env.append((_str(item.get("name")), _str(item.get("value"))))
    files = [f for f in (raw.get("AdditionalFiles") or []) if isinstance(f, str)]
    auto = raw.get("AutoUpdate")
    auto = auto if isinstance(auto, dict) else {}
    access = raw.get("ResourceControl")
    access = access if isinstance(access, dict) else {}
    return PortainerStack(
        id=_int(raw.get("Id")),
        name=_str(raw.get("Name")),
        type=_int(raw.get("Type")),
        endpoint_id=_int(raw.get("EndpointId")),
        project_path=_str(raw.get("ProjectPath")),
        entry_point=_str(raw.get("EntryPoint")),
        env=env,
        additional_files=files,
        git=parse_git(raw.get("GitConfig")),
        status=_int(raw.get("Status")),
        webhook=bool(_str(auto.get("Webhook"))),
        polling=bool(_str(auto.get("Interval"))),
        access=any(access.get(key) for key in ("Public", "UserAccesses", "TeamAccesses")),
    )


def split_image(reference: str) -> tuple[str, str | None]:
    """``fromImage`` and ``tag`` of a pull: a digest reference goes whole in ``fromImage``
    (K9); otherwise the tag after the last ``:`` of the last path component (``latest``)."""
    if "@" in reference:
        return reference, None
    head, _, last = reference.rpartition("/")
    if ":" in last:
        name, tag = last.rsplit(":", 1)
        return (f"{head}/{name}" if head else name), tag
    return reference, "latest"


# --- client --------------------------------------------------------------------------------


NO_ANSWER = frozenset({"unreachable", "timeout", "http_502", "http_503", "http_504"})
"""Codes that say nothing about Portainer's own state: it did not answer, or a proxy before it
answered in its place. Where a stack is stopped they mean "ask again", never "no"."""


def _portainers_own(response: httpx.Response) -> bool:
    """Portainer's errors, and those of a Docker it asks, are a JSON object with ``message``. A
    reverse proxy that has lost Portainer (a restart, an update) answers 404 with a text or page of
    its own: that must never read as "the stack was deleted"."""
    try:
        data = response.json()
    except ValueError:
        return False
    return isinstance(data, dict) and "message" in data


class PortainerClient:
    """One instance. Use as an async context manager. ``transport`` replaces the network
    (tests)."""

    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        allow_http: bool = False,
        pinned_cert_pem: str | None = None,
        ca_pem: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        backups: BackupWindow | None = None,
    ) -> None:
        self._backups = backups
        self.base = check_url(url, allow_http=allow_http)
        self._pinned = bool(pinned_cert_pem)
        kwargs: dict[str, Any] = {}
        if transport is not None:
            kwargs["transport"] = transport
        elif self.base.startswith("https://"):
            kwargs["verify"] = ssl_context(pinned_cert_pem=pinned_cert_pem, ca_pem=ca_pem)
        self._http = httpx.AsyncClient(
            base_url=self.base,
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            **kwargs,
        )

    async def __aenter__(self) -> "PortainerClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _transport_error(self, err: Exception) -> PortainerError:
        cause: BaseException | None = err
        while cause is not None:
            if isinstance(cause, ssl.SSLCertVerificationError):
                if self._pinned:
                    return PortainerError(
                        "certificate changed: Portainer presents a different certificate than "
                        "the one trusted; check it and trust the new one",
                        code="certificate_changed",
                    )
                return PortainerError(
                    "Portainer's certificate is not trusted (unknown issuer or wrong host name)",
                    code="certificate_untrusted",
                )
            cause = cause.__cause__ or cause.__context__
        if isinstance(err, httpx.TimeoutException):
            return PortainerError("Portainer did not answer in time", code="timeout")
        return PortainerError("Portainer could not be reached", code="unreachable")

    def _status_error(self, response: httpx.Response) -> PortainerError:
        status = response.status_code
        if status in (401, 403):
            return PortainerError(
                "Portainer refused the API key (it must belong to an administrator)",
                code="key_refused",
            )
        if status == 404:
            if not _portainers_own(response):
                return PortainerError("Portainer could not be reached", code="unreachable")
            return PortainerError("not found in Portainer", code="not_found")
        if status == 409:
            return PortainerError("conflict in Portainer", code="conflict")
        return PortainerError(f"Portainer answered HTTP {status}", code=f"http_{status}")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        ok: tuple[int, ...] = (200,),
        timeout: float = TIMEOUT,
    ) -> httpx.Response:
        for _ in range(READ_REPEATS if method == "GET" and self._backups is not None else 0):
            assert self._backups is not None
            mark = self._backups.mark()
            try:
                return await self._request_once(
                    method, path, params=params, body=body, ok=ok, timeout=timeout
                )
            except PortainerError as err:
                closed = err.code == "key_refused" or err.code.startswith("http_5")
                if not closed or not await self._backups.met(mark):
                    raise
        return await self._request_once(
            method, path, params=params, body=body, ok=ok, timeout=timeout
        )

    async def _request_once(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None,
        body: Any,
        ok: tuple[int, ...],
        timeout: float,
    ) -> httpx.Response:
        try:
            response = await self._http.request(
                method,
                path,
                params=params,
                content=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json"} if body is not None else None,
                timeout=timeout,
            )
        except httpx.HTTPError as err:
            raise self._transport_error(err) from None
        if response.status_code not in ok:
            raise self._status_error(response)
        if len(response.content) > MAX_BODY:
            raise PortainerError("Portainer's answer is too large", code="too_large")
        return response

    async def _json(
        self, path: str, params: dict[str, Any] | None = None, timeout: float = TIMEOUT
    ) -> Any:
        response = await self._request("GET", path, params=params, timeout=timeout)
        try:
            return response.json()
        except ValueError:
            raise PortainerError("Portainer's answer is not JSON", code="bad_answer") from None

    async def version(self) -> str:
        data = await self._json("/api/status")
        return _str(data.get("Version"))[:64] if isinstance(data, dict) else ""

    async def environments(self) -> list[Environment]:
        data = await self._json("/api/endpoints")
        if not isinstance(data, list):
            raise PortainerError("unexpected environments answer", code="bad_answer")
        return [env for env in map(parse_environment, data) if env is not None]

    async def engine_of(self, env: Environment) -> str:
        """The engine ID of an environment; for an Edge Agent, once its tunnel is open."""
        if env.type != TYPE_EDGE:
            return await self.engine_id(env.id)
        loop = asyncio.get_running_loop()
        end = loop.time() + min(env.checkin_seconds, EDGE_WAIT)
        while True:
            try:
                return await self.engine_id(env.id, timeout=EDGE_TIMEOUT)
            except PortainerError as err:
                if not err.code.startswith("http_5") or loop.time() >= end:
                    raise
            await asyncio.sleep(1)

    async def engine_id(self, endpoint_id: int, timeout: float = TIMEOUT) -> str:
        data = await self._json(f"/api/endpoints/{int(endpoint_id)}/docker/info", timeout=timeout)
        return _str(data.get("ID"))[:128] if isinstance(data, dict) else ""

    async def stacks(self, endpoint_id: int) -> list[PortainerStack]:
        data = await self._json(
            "/api/stacks", params={"filters": json.dumps({"EndpointID": int(endpoint_id)})}
        )
        if not isinstance(data, list):
            raise PortainerError("unexpected stacks answer", code="bad_answer")
        return [s for s in map(parse_stack, data) if s is not None]

    async def stacks_all(self) -> list[PortainerStack]:
        """``GET /api/stacks`` without a filter: the stacks of every environment (stage 10:
        a stack name used on another environment of the same instance)."""
        data = await self._json("/api/stacks")
        if not isinstance(data, list):
            raise PortainerError("unexpected stacks answer", code="bad_answer")
        return [s for s in map(parse_stack, data) if s is not None]

    async def stack(self, stack_id: int) -> PortainerStack:
        found = parse_stack(await self._json(f"/api/stacks/{int(stack_id)}"))
        if found is None:
            raise PortainerError("unexpected stack answer", code="bad_answer")
        return found

    async def raw_stack(self, stack_id: int) -> RawStack:
        data = await self._json(f"/api/stacks/{int(stack_id)}")
        found = parse_stack(data)
        if found is None or found.id != int(stack_id):
            raise PortainerError("unexpected stack answer", code="bad_answer")
        return RawStack(found, data)

    async def set_auto_update(self, record: RawStack, auto: dict[str, Any] | None) -> None:
        """``POST /api/stacks/{id}/git`` with everything as ``record`` has it and ``AutoUpdate``
        replaced (spike B2; ``stack_update_git.go`` of 2.39.9 and 2.45.5: every field left out
        is emptied). 2.45 takes the address and login from ``SourceID``. 2.39 keeps the stored
        password when it is sent empty, and asks the Git server when there is a login."""
        raw = record.raw
        git = raw.get("GitConfig") if isinstance(raw.get("GitConfig"), dict) else {}
        assert isinstance(git, dict)
        login = git.get("Authentication") if isinstance(git.get("Authentication"), dict) else None
        body: dict[str, Any] = {
            "AutoUpdate": auto,
            "Env": raw.get("Env") or [],
            "RepositoryReferenceName": _str(git.get("ReferenceName")),
            "TLSSkipVerify": git.get("TLSSkipVerify") is True,
            "RepositoryAuthentication": login is not None,
            "RepositoryUsername": _str((login or {}).get("Username")),
            "RepositoryPassword": "",
        }
        if record.git_source_id:
            body["SourceID"] = record.git_source_id
        else:
            body["RepositoryAuthorizationType"] = _int((login or {}).get("AuthorizationType"))
        await self._request(
            "POST",
            f"/api/stacks/{record.stack.id}/git",
            params={"endpointId": record.stack.endpoint_id},
            body=body,
        )

    async def associate_stack(self, stack_id: int, endpoint_id: int, *, running: bool) -> None:
        """``PUT /api/stacks/{id}/associate`` (spike A1, B3, M5): the record and its access rule
        go to ``endpoint_id``, active or inactive; no container is touched. Portainer writes the
        access rule before it checks the environment, so an environment it does not have is
        refused here."""
        if endpoint_id not in {env.id for env in await self.environments()}:
            raise PortainerError("Portainer has no such environment", code="environment_gone")
        await self._request(
            "PUT",
            f"/api/stacks/{int(stack_id)}/associate",
            params={
                "endpointId": int(endpoint_id),
                "orphanedRunning": "true" if running else "false",
            },
        )

    async def start_stack(self, stack_id: int, endpoint_id: int, wait: timedelta) -> str:
        """``POST /api/stacks/{id}/start``: ``compose up`` from Portainer's own files. It answers
        when that ended, and goes on when the caller left (spike A4). Only Portainer's own error
        body counts as its answer; what a proxy says does not.

        ``started``; ``refused`` (4xx: its checks said no, nothing was run); ``failed`` (the
        ``compose up`` failed, containers may be left); ``no_image`` (the same, because an image
        could not be downloaded); ``not_sent``; ``unclear``. The answer's text goes nowhere."""
        try:
            response = await self._http.request(
                "POST",
                f"/api/stacks/{int(stack_id)}/start",
                params={"endpointId": int(endpoint_id)},
                timeout=httpx.Timeout(TIMEOUT, read=wait.total_seconds()),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return "not_sent"
        except httpx.HTTPError:
            return "unclear"
        if response.status_code == 200:
            return "started"
        try:
            data = response.json()
        except ValueError:
            return "unclear"
        if not isinstance(data, dict) or not {"message", "details"} <= data.keys():
            return "unclear"
        if 400 <= response.status_code < 500:
            return "refused"
        return "no_image" if _NO_IMAGE.search(str(data["details"])) else "failed"

    async def edge_stack_file(self, stack_id: int, project: str) -> str:
        """The Compose file of the Edge Stack that runs as ``project`` (``edge_<name>``)."""
        data = await self._json(f"/api/edge_stacks/{int(stack_id)}")
        name = _str(data.get("Name")) if isinstance(data, dict) else ""
        if f"edge_{name}".lower() != project.lower():
            raise PortainerError("Edge Stack not found", code="not_found", status=404)
        return await self._file(f"/api/edge_stacks/{int(stack_id)}/file")

    async def stack_file(self, stack_id: int) -> str:
        return await self._file(f"/api/stacks/{int(stack_id)}/file")

    async def _file(self, path: str) -> str:
        data = await self._json(path)
        if not isinstance(data, dict) or not isinstance(data.get("StackFileContent"), str):
            raise PortainerError("unexpected stack file answer", code="bad_answer")
        content: str = data["StackFileContent"]
        return content

    async def create_standalone_string_stack(
        self, endpoint_id: int, name: str, content: str, env: list[dict[str, str]]
    ) -> int:
        """``POST /api/stacks/create/standalone/string?endpointId=<id>`` (stage 10, restore
        on a Portainer node): returns the new stack's ``Id``. The body holds the file and the
        environment values: never logged; errors carry the status only."""
        response = await self._request(
            "POST",
            "/api/stacks/create/standalone/string",
            params={"endpointId": int(endpoint_id)},
            body={"name": name, "stackFileContent": content, "env": env},
        )
        try:
            data = response.json()
        except ValueError:
            raise PortainerError("Portainer's answer is not JSON", code="bad_answer") from None
        if not isinstance(data, dict) or not isinstance(data.get("Id"), int):
            raise PortainerError("unexpected stack answer", code="bad_answer")
        return int(data["Id"])

    async def delete_stack(self, stack_id: int, endpoint_id: int) -> bool:
        """``DELETE /api/stacks/{id}?endpointId=<id>`` (phase 2: rollback on the arrival node,
        phase D on the old node). Portainer removes the stack's containers and keeps its named
        volumes (phase 2 central design, Verified 2, on 2.39.9 and 2.45.5). False when the
        stack was already gone (404)."""
        try:
            await self._request(
                "DELETE",
                f"/api/stacks/{int(stack_id)}",
                params={"endpointId": int(endpoint_id)},
                ok=(200, 204),
            )
        except PortainerError as err:
            if err.code == "not_found":
                return False
            raise
        return True

    async def endpoint_public_address(self, endpoint_id: int) -> str:
        """``PublicURL`` of an environment (``GET /api/endpoints/{id}``), the address shown in
        the reverse-proxy reminder; "" when Portainer has none. Read from Portainer's source
        (``portainer.Endpoint.PublicURL``), not yet from a running instance (open point 5)."""
        data = await self._json(f"/api/endpoints/{int(endpoint_id)}")
        if not isinstance(data, dict):
            raise PortainerError("unexpected environment answer", code="bad_answer")
        return _str(data.get("PublicURL"))[:255]

    # --- Docker proxy (agent installation) --------------------------------------------

    def _docker(self, endpoint_id: int, path: str) -> str:
        return f"/api/endpoints/{int(endpoint_id)}/docker{path}"

    async def pull_image(self, endpoint_id: int, reference: str) -> None:
        from_image, tag = split_image(reference)
        params = {"fromImage": from_image}
        if tag is not None:
            params["tag"] = tag
        try:
            async with self._http.stream(
                "POST",
                self._docker(endpoint_id, "/images/create"),
                params=params,
                timeout=httpx.Timeout(TIMEOUT, read=PULL_TIMEOUT),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise self._status_error(response)
                async for line in _lines(response.aiter_bytes()):
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and (entry.get("error") or entry.get("errorDetail")):
                        raise PortainerError(
                            "the image could not be pulled on the node", code="pull_failed"
                        )
        except httpx.HTTPError as err:
            raise self._transport_error(err) from None

    async def create_container(self, endpoint_id: int, name: str, body: dict[str, Any]) -> str:
        try:
            response = await self._request(
                "POST",
                self._docker(endpoint_id, "/containers/create"),
                params={"name": name},
                body=body,
                ok=(200, 201),
            )
        except PortainerError as err:
            if err.code == "conflict":
                raise PortainerError(
                    "an agent container already exists in this environment",
                    code="agent_container_exists",
                    status=409,
                ) from None
            raise
        try:
            data = response.json()
        except ValueError:
            data = None
        container_id = data.get("Id") if isinstance(data, dict) else None
        if not isinstance(container_id, str) or not container_id:
            raise PortainerError("unexpected create answer", code="bad_answer")
        return container_id

    async def start_container(self, endpoint_id: int, container_id: str) -> None:
        """Start; on HTTP 400 (Portainer Agent 2.39.x refuses ``start``, K9) restart instead,
        which starts a created container."""
        try:
            await self._request(
                "POST",
                self._docker(endpoint_id, f"/containers/{container_id}/start"),
                ok=(204, 304),
            )
        except PortainerError as err:
            if err.code != "http_400":
                raise
            await self._request(
                "POST",
                self._docker(endpoint_id, f"/containers/{container_id}/restart"),
                params={"t": 0},
                ok=(204,),
            )

    async def remove_container(self, endpoint_id: int, container: str) -> None:
        await self._request(
            "DELETE",
            self._docker(endpoint_id, f"/containers/{container}"),
            params={"force": "true", "v": "true"},
            ok=(204,),
        )

    async def remove_volume(self, endpoint_id: int, name: str) -> None:
        await self._request("DELETE", self._docker(endpoint_id, f"/volumes/{name}"), ok=(204,))

    # --- configuration backup ----------------------------------------------------------------

    async def download_backup(
        self, password: str, to: BinaryIO, *, limit: int, wait: timedelta
    ) -> tuple[int, str]:
        """``POST /api/backup`` (phase 2 Portainer design, 2.1): the archive, encrypted by
        Portainer with ``password``, written to ``to`` as it comes. Returns its size and SHA-256.
        ``wait`` is how long Portainer may be silent: a backup waits for every deployment in
        progress. More than ``limit`` bytes: ``archive_too_large``. A cut body raises
        ``unreachable``; a whole one is still no proof of a good archive
        (:mod:`ferryway_central.portainer.archive`)."""
        size, digest = 0, hashlib.sha256()

        def write(chunk: bytes) -> None:
            digest.update(chunk)
            to.write(chunk)

        try:
            async with self._http.stream(
                "POST",
                "/api/backup",
                content=json.dumps({"password": password}).encode(),
                headers={"Content-Type": "application/json"},
                timeout=httpx.Timeout(TIMEOUT, read=wait.total_seconds()),
            ) as response:
                if response.status_code == 408:
                    raise PortainerError("Portainer is busy", code="timeout")
                if response.status_code != 200:
                    raise self._status_error(response)
                async for chunk in response.aiter_bytes(BACKUP_CHUNK):
                    size += len(chunk)
                    if size > limit:
                        raise PortainerError(
                            "Portainer's backup is too large", code="archive_too_large"
                        )
                    await asyncio.to_thread(write, chunk)
        except httpx.HTTPError as err:
            raise self._transport_error(err) from None
        return size, digest.hexdigest()


async def _lines(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    buffer = b""
    async for chunk in chunks:
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if line.strip():
                yield line
        if len(buffer) > MAX_BODY:
            raise PortainerError("Portainer's answer is too large", code="too_large")
    if buffer.strip():
        yield buffer


def version_supported(version: str) -> bool:
    return any(version.startswith(prefix) for prefix in SUPPORTED_VERSIONS)
