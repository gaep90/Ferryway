"""Internal application of the agent endpoints, served on ``agent_listen_port`` (8081).

Only the internal proxy (Caddy, agent port 8443) may reach this port: it terminates TLS, verifies
client certificates and forwards the identity headers read by
:mod:`ferryway_central.channel.identity`. These routes are not mounted on the public
application (8080), and the public application never reads the identity headers.

The port listens on the container network, so being reachable is not proof of being the proxy:
every request must carry the proxy's shared secret in ``X-Ferryway-Proxy-Auth``
(:func:`ferryway_central.agent_endpoint.ensure_proxy_secret`). Without it (or before the
secret is loaded) HTTP requests get 403 and WebSocket handshakes are refused before ``accept``,
so a forged identity header from any other peer is never read.

- ``POST /agent/v1/enroll`` (no client certificate): one-time token + CSR -> node certificate.
  10 requests per minute per client address; every refusal answers 401 with the same generic
  message, burns the token if it exists and writes an audit entry.
- ``GET /agent/v1/channel``: WebSocket of an enrolled node (:mod:`ferryway_central.channel`).
- ``GET /agent/v1/data-authz``: the proxy's per-request data permission
  (:mod:`ferryway_central.destinations.authz`).

The runtime is shared with the public application, whose lifespan sets ``app.state.runtime``.
"""

import hmac
import json
import logging
import re
import time
from datetime import datetime
from typing import Annotated, Any

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.types import ASGIApp, Receive, Scope, Send

from ferryway_central import __version__, audit
from ferryway_central.channel import identity, protocol, renewal
from ferryway_central.channel.handler import ChannelSession
from ferryway_central.clock import utcnow
from ferryway_central.db.models import EnrollmentToken, Outcome
from ferryway_central.destinations import authz
from ferryway_central.nodes import enrollment
from ferryway_central.runtime import Runtime
from ferryway_central.security import pki

log = logging.getLogger(__name__)

MAX_ENROLL_BODY = 64 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
REFUSED_MESSAGE = (
    "enrolment refused: the token is unknown, used or expired, or the request is invalid; "
    "create a new enrolment in the Ferryway web interface"
)

Short = Annotated[str, Field(max_length=128)]


class EnrollIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    token: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
    csr_pem: Annotated[str, Field(min_length=1, max_length=renewal.MAX_CSR_BYTES)]
    node_name: Short = ""
    agent_version: Short = ""
    docker_version: Short = ""
    docker_engine_id: Short = ""
    architecture: Short = ""


HEADER_PROXY_AUTH = "X-Ferryway-Proxy-Auth"
_PROXY_AUTH_KEY = HEADER_PROXY_AUTH.lower().encode("ascii")
_REFUSAL_LOG_EVERY = 60.0


class ProxyGuard:
    """ASGI middleware: refuse every request that does not carry the internal proxy's secret
    (compared in constant time). ``app_state.proxy_secret`` is None until the lifespan of the
    public application has loaded it; until then everything is refused."""

    def __init__(self, app: ASGIApp, app_state: Any) -> None:
        self.app = app
        self.state = app_state
        self._last_log = 0.0

    def _allowed(self, scope: Scope) -> bool:
        secret: str | None = getattr(self.state, "proxy_secret", None)
        if not secret:
            return False
        presented = b""
        for key, value in scope.get("headers", []):
            if key == _PROXY_AUTH_KEY:
                presented = value
                break
        return hmac.compare_digest(presented, secret.encode("ascii"))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or self._allowed(scope):
            await self.app(scope, receive, send)
            return
        now = time.monotonic()
        if now - self._last_log >= _REFUSAL_LOG_EVERY:
            self._last_log = now
            client = scope.get("client")
            log.warning(
                "request to the internal agent port from %s without the proxy secret refused; "
                "only the internal proxy (caddy) may reach this port: do not publish it",
                client[0] if client else "unknown address",
            )
        if scope["type"] == "websocket":
            # Closing before accept makes the server answer the handshake with 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse({"detail": "forbidden"}, status_code=403)
        await response(scope, receive, send)


def _runtime(app: Any) -> Runtime | None:
    runtime: Runtime | None = getattr(app.state, "runtime", None)
    if runtime is None or not runtime.setup_completed or runtime.keys is None:
        return None
    return runtime


def _clip(value: str, size: int) -> str:
    return protocol.clean_text(value, size)


async def _read_body(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_ENROLL_BODY:
            return None
    return bytes(body)


def create_agent_app() -> FastAPI:
    """The internal application; ``app.state.runtime`` is set by the public app's lifespan."""
    app = FastAPI(
        title="Ferryway agent endpoints",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.runtime = None
    app.state.proxy_secret = None
    app.add_middleware(ProxyGuard, app_state=app.state)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/agent/v1/enroll")
    async def enroll(request: Request) -> JSONResponse:
        runtime = _runtime(request.app)
        if runtime is None:
            return JSONResponse({"detail": "the central is not ready"}, status_code=503)
        ip = identity.forwarded_client_ip(
            request.headers, request.client.host if request.client else None
        )
        if runtime.enroll_limiter.blocked(ip):
            return JSONResponse(
                {"detail": "too many enrolment requests; try again in a minute"},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        runtime.enroll_limiter.add(ip)
        return await _enroll(runtime, request, ip)

    app.add_api_route("/agent/v1/data-authz", authz.endpoint, methods=["GET"])

    @app.websocket("/agent/v1/channel")
    async def channel(websocket: WebSocket) -> None:
        runtime = _runtime(websocket.app)
        if runtime is None:
            await websocket.close(protocol.CLOSE_TRY_AGAIN_LATER)
            return
        fingerprint = identity.forwarded_fingerprint(websocket.headers)
        await ChannelSession(websocket, runtime, fingerprint).run()

    return app


def _parse(body: bytes | None) -> tuple[EnrollIn | None, str | None]:
    """The request, or None and the token string found in it (to burn it)."""
    if body is None:
        return None, None
    try:
        raw = json.loads(body)
    except ValueError:
        return None, None
    token = raw.get("token") if isinstance(raw, dict) else None
    # Tokens are base64url: anything else cannot exist (and may not even encode as UTF-8).
    token = token if isinstance(token, str) and _TOKEN_RE.match(token) else None
    try:
        return EnrollIn.model_validate(raw), token
    except ValidationError:
        return None, token


async def _enroll(runtime: Runtime, request: Request, ip: str | None) -> JSONResponse:
    assert runtime.keys is not None
    body, token = _parse(await _read_body(request))
    now = utcnow()
    async with runtime.session_factory() as db:
        try:
            if body is None:
                raise enrollment.EnrollmentRefusedError("request_invalid")
            ca = await pki.load_ca(db, runtime.keys.db_secrets)
            if ca is None:
                raise enrollment.EnrollmentRefusedError("no_ca")
            info = enrollment.AgentInfo(
                node_name=_clip(body.node_name, 64),
                agent_version=_clip(body.agent_version, 64),
                docker_version=_clip(body.docker_version, 64),
                docker_engine_id=_clip(body.docker_engine_id, 128),
                architecture=_clip(body.architecture, 16),
            )
            done = await enrollment.enroll(
                db,
                ca=ca,
                token=body.token,
                csr_pem=body.csr_pem,
                info=info,
                lifetime=await renewal.lifetime(db),
                now=now,
            )
            await audit.record(
                db,
                action="node.enroll",
                actor_name="agent",
                target=f"node:{done.node.id}",
                ip=ip,
                detail={
                    "name": done.node.name,
                    "reported_name": info.node_name,
                    "agent_version": info.agent_version,
                    "docker_version": info.docker_version,
                    "architecture": info.architecture,
                    "serial": done.certificate.serial_hex,
                },
                at=now,
            )
            await db.commit()
        except (enrollment.EnrollmentRefusedError, SQLAlchemyError) as err:
            if isinstance(err, enrollment.EnrollmentRefusedError):
                reason = err.reason
            elif isinstance(err, IntegrityError):
                reason = "name_taken"
            else:
                reason = "database_error"
                log.warning("enrolment failed in the database: %s", type(err).__name__)
            await db.rollback()
            await _refused(runtime, token, reason, ip, now)
            return JSONResponse({"detail": REFUSED_MESSAGE}, status_code=401)
    log.info("node %s enrolled from %s", done.node.name, ip or "unknown address")
    return JSONResponse(
        {
            "node_id": str(done.node.id),
            "certificate_pem": done.certificate.cert_pem,
            "ca_pem": ca.cert_pem,
        }
    )


async def _refused(
    runtime: Runtime, token: str | None, reason: str, ip: str | None, now: datetime
) -> None:
    """Burn the presented token (if it exists) and audit the refusal, in a new transaction."""
    async with runtime.session_factory() as db:
        row = None
        if token:
            row = await db.scalar(
                select(EnrollmentToken).where(
                    EnrollmentToken.token_hash == enrollment.hash_token(token)
                )
            )
        if row is not None:
            await enrollment.burn(db, row.id, now)
        await audit.record(
            db,
            action="node.enroll",
            outcome=Outcome.FAILURE,
            actor_name="agent",
            target=f"enrollment:{row.id}" if row is not None else None,
            ip=ip,
            detail={"reason": reason, **({"name": row.name} if row is not None else {})},
            at=now,
        )
        await db.commit()
    log.warning("enrolment refused from %s: %s", ip or "unknown address", reason)
