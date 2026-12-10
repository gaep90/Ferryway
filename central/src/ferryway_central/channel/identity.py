"""Node identification on the agent port.

The internal proxy (Caddy) verifies the client certificate against the private CA and forwards
``X-Ferryway-Client-Verified: 1``, ``X-Ferryway-Client-Fingerprint`` (SHA-256 of the leaf DER,
lower-case hex) and ``X-Ferryway-Client-Serial``, replacing any copy sent by the client. These
headers are read only by the internal application (port 8081), never by the public one.

Without a client certificate Caddy 2.11.9 still renders the fingerprint placeholder, as the
SHA-256 of empty input (observed with the ``caddy:2.11.9`` image in stage 3; the Caddyfile
therefore tests for the certificate itself): that value is refused here as well.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from ferryway_central import audit
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

log = logging.getLogger(__name__)

HEADER_VERIFIED = "X-Ferryway-Client-Verified"
HEADER_FINGERPRINT = "X-Ferryway-Client-Fingerprint"
HEADER_SERIAL = "X-Ferryway-Client-Serial"
HEADER_CLIENT_IP = "X-Ferryway-Client-Ip"

_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def forwarded_fingerprint(headers: Headers) -> str | None:
    """Fingerprint of the verified client certificate, or None when there is none."""
    if headers.get(HEADER_VERIFIED) != "1":
        return None
    value = headers.get(HEADER_FINGERPRINT, "").strip().lower().replace(":", "")
    if not _FINGERPRINT_RE.match(value) or value == EMPTY_SHA256:
        return None
    return value


def forwarded_client_ip(headers: Headers, peer: str | None) -> str | None:
    """Agent address as reported by the internal proxy, else the peer address."""
    value = headers.get(HEADER_CLIENT_IP, "").strip()
    return value[:64] if value else peer


@dataclass(frozen=True)
class Identity:
    node_id: UUID
    node_name: str
    certificate_id: UUID
    certificate_not_after: datetime
    pending: bool = False
    """The certificate was a renewed one not yet confirmed when identified (informational: the
    handler re-reads the status after Hello and activates it if it is still pending)."""


@dataclass(frozen=True)
class Refusal:
    reason: pb.RefusedReason
    detail: str


UNKNOWN = Refusal(
    pb.REFUSED_REASON_UNKNOWN_NODE,
    "certificate not known to this central; enrol the node again",
)
REVOKED = Refusal(pb.REFUSED_REASON_REVOKED, "this node was revoked; enrol it again to reconnect")
EXPIRED = Refusal(pb.REFUSED_REASON_UNKNOWN_NODE, "certificate expired; enrol the node again")
REPLACED = Refusal(pb.REFUSED_REASON_UNKNOWN_NODE, "certificate replaced by a newer one")


async def identify(db: AsyncSession, fingerprint: str | None, now: datetime) -> Identity | Refusal:
    """Node of the presented certificate (reads only).

    Accepted: an ``active`` certificate, not expired, of a node that is active and not
    deleted. A ``pending`` certificate (issued by a renewal whose ``CertificateInstalled`` never
    arrived, for example because the central restarted) proves that the agent installed it; it
    is accepted with ``pending`` set and the handler activates it once Hello succeeded, in the
    same step that registers the connection, unless the agent's previous connection activated
    it meanwhile (``CertificateInstalled``).

    The internal proxy already refuses expired client certificates in the TLS handshake (Go's
    chain verification checks the validity period); the check here is a second line.
    """
    if fingerprint is None:
        return UNKNOWN
    cert = await db.scalar(select(Certificate).where(Certificate.fingerprint_sha256 == fingerprint))
    if cert is None:
        return UNKNOWN
    node = await db.get(Node, cert.node_id)
    if node is None or node.deleted_at is not None:
        return UNKNOWN
    if node.status == NodeStatus.REVOKED.value or cert.status == CertificateStatus.REVOKED.value:
        return REVOKED
    if cert.not_after <= now:
        return EXPIRED
    if cert.status not in (CertificateStatus.ACTIVE.value, CertificateStatus.PENDING.value):
        return REPLACED
    return Identity(
        node_id=node.id,
        node_name=node.name,
        certificate_id=cert.id,
        certificate_not_after=cert.not_after,
        pending=cert.status == CertificateStatus.PENDING.value,
    )


async def activate(db: AsyncSession, node: Node, cert_id: UUID, now: datetime) -> bool:
    """Make the pending certificate ``cert_id`` the node's active one; the active one and any
    other pending one become superseded (flushes; caller commits).

    The activation is conditional (``WHERE status = 'pending'``): False when the certificate
    is no longer pending, for example because a revocation committed meanwhile; the caller
    must then roll back (the other certificates were already superseded in this
    transaction). The others are superseded first because of the partial unique index on the
    active certificate of a node."""
    await db.execute(
        update(Certificate)
        .where(
            Certificate.node_id == node.id,
            Certificate.id != cert_id,
            Certificate.status.in_(
                [CertificateStatus.ACTIVE.value, CertificateStatus.PENDING.value]
            ),
        )
        .values(status=CertificateStatus.SUPERSEDED.value)
        .execution_options(synchronize_session=False)
    )
    result = await db.execute(
        update(Certificate)
        .where(Certificate.id == cert_id, Certificate.status == CertificateStatus.PENDING.value)
        .values(status=CertificateStatus.ACTIVE.value)
        .execution_options(synchronize_session=False)
    )
    assert isinstance(result, CursorResult)
    if result.rowcount != 1:
        return False
    cert = await db.get(Certificate, cert_id, populate_existing=True)
    assert cert is not None
    await audit.record(
        db,
        action="node.certificate_renew",
        target=f"node:{node.id}",
        detail={"name": node.name, "serial": cert.serial, "not_after": cert.not_after.isoformat()},
        at=now,
    )
    return True
