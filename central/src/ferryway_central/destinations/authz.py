"""Per-request data permission: ``GET /agent/v1/data-authz`` on the internal port.

The internal proxy (Caddy) calls it with ``forward_auth`` before every request under
``/repo/<destination>/<repository>/`` and forwards ``X-Ferryway-Original-Method`` and
``X-Ferryway-Original-Uri`` (the raw URI as sent: Caddy cleans the path for its own matching,
so ``/repo/A/../B/...`` still reaches this check; check D2). The answer is 204 or 403 with an
empty body; the reason goes to a debug log line.

Checks, in order (the specification's five checks, plus shape and method):

1. the proxy secret (:class:`ferryway_central.agent_api.ProxyGuard`) and a verified client
   certificate;
2. the certificate is active and valid now, its node active and not deleted;
3. the raw URI is ``/repo/<uuid>/<uuid>/`` followed by ``config`` or
   ``(data|keys|locks|snapshots|index)/`` and an optional 64-hex name: no query (nodes never
   create repositories), no ``%``, no ``..``, no ``//``;
4. a grant in force for (node, repository) whose operation is in progress, assigned to that
   node, on a repository of that destination (:func:`.grants.find_for_request`);
5. the method fits the grant: ``write`` = GET, HEAD, POST of a named file under ``data``,
   ``index``, ``snapshots`` or ``locks`` (never ``config``, ``keys`` or a folder), DELETE of a
   lock file only; ``read`` = GET and HEAD only.

``rclone serve restic --append-only`` is the second layer: it refuses overwriting a file and
any delete but a lock's (checks C1, D2).
"""

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi import Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.channel import identity
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.db.models_destinations import Destination, GrantMode
from ferryway_central.destinations import grants

log = logging.getLogger(__name__)

HEADER_METHOD = "X-Ferryway-Original-Method"
HEADER_URI = "X-Ferryway-Original-Uri"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_PATH = re.compile(
    rf"^/repo/(?P<dest>{_UUID})/(?P<repo>{_UUID})/"
    r"(?P<rest>config|(?P<type>data|keys|locks|snapshots|index)/(?P<name>[0-9a-f]{64})?)$"
)
READ_METHODS = frozenset({"GET", "HEAD"})
WRITE_TYPES = frozenset({"data", "index", "snapshots", "locks"})
"""Folders a backup writes to; never ``keys`` (only ``init`` and ``key add`` write there)."""


@dataclass(frozen=True)
class Target:
    destination_id: UUID
    repository_id: UUID
    is_config: bool
    type: str | None
    name: str | None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


def parse(uri: str) -> Target | None:
    """The target of a raw request URI, or None when its shape is refused."""
    if not uri or "?" in uri or "%" in uri or "//" in uri or ".." in uri or "#" in uri:
        return None
    m = _PATH.match(uri)
    if m is None:
        return None
    return Target(UUID(m["dest"]), UUID(m["repo"]), m["rest"] == "config", m["type"], m["name"])


def method_allowed(mode: str, method: str, target: Target) -> bool:
    if method in READ_METHODS:
        return True
    if mode != GrantMode.WRITE.value:
        return False
    if method == "POST":
        return target.name is not None and target.type in WRITE_TYPES
    if method == "DELETE":
        return target.type == "locks" and target.name is not None
    return False


async def decide(
    db: AsyncSession, *, fingerprint: str | None, method: str, uri: str, now: datetime
) -> Decision:
    if fingerprint is None:
        return Decision(False, "no client certificate")
    target = parse(uri)
    if target is None:
        return Decision(False, "path shape")
    method = method.upper()
    if method not in ("GET", "HEAD", "POST", "DELETE"):
        return Decision(False, "method")
    cert = await db.scalar(select(Certificate).where(Certificate.fingerprint_sha256 == fingerprint))
    if (
        cert is None
        or cert.status != CertificateStatus.ACTIVE.value
        or not cert.not_before <= now < cert.not_after
    ):
        return Decision(False, "certificate")
    node = await db.get(Node, cert.node_id)
    if node is None or node.status != NodeStatus.ACTIVE.value or node.deleted_at is not None:
        return Decision(False, "node")
    destination = await db.get(Destination, target.destination_id)
    if destination is None or not destination.enabled:
        return Decision(False, "destination")
    found = await grants.find_for_request(
        db, node.id, target.destination_id, target.repository_id, now
    )
    if not found:
        return Decision(False, "no operation in progress on this repository")
    if not any(method_allowed(g.mode, method, target) for g in found):
        return Decision(False, f"method {method} not allowed by the grant")
    return Decision(True, ",".join(sorted({g.mode for g in found})))


async def endpoint(request: Request) -> Response:
    """The route handler (registered on the internal application)."""
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None or not runtime.setup_completed:
        return Response(status_code=403)
    fingerprint = identity.forwarded_fingerprint(request.headers)
    method = request.headers.get(HEADER_METHOD, "")
    uri = request.headers.get(HEADER_URI, "")
    async with runtime.session_factory() as db:
        decision = await decide(db, fingerprint=fingerprint, method=method, uri=uri, now=utcnow())
    if not decision.allowed:
        log.debug("data request refused (%s): %r %r", decision.reason, method[:8], uri[:200])
        return Response(status_code=403)
    return Response(status_code=204)
