"""Certificate renewal over the channel.

1. The agent sends ``CertificateRenewalRequest{csr}`` (two thirds into the lifetime, retried
   hourly, a new key each time). :func:`issue` creates a ``pending`` certificate (any older
   pending one of the node becomes superseded) and returns ``NewCertificate``.
2. The agent stores key and certificate atomically and sends ``CertificateInstalled{serial}``.
   :func:`install` makes that certificate ``active`` and the previous one ``superseded``; the
   handler then closes the channel so the agent reconnects with the new certificate.

A pending certificate presented at connection time is activated too, after Hello (see
:mod:`ferryway_central.channel.handler`).

Requests are throttled, since each one costs a CA signature, a certificate row and an audit
entry: a request is refused (nothing issued) when the connection's certificate is not active or
has expired, before two thirds of its lifetime minus :func:`early_tolerance` (clock skew), and
within :func:`min_interval` of the node's newest certificate or of its previous request (the
handler keeps the time of the last request per node). Only the first refusal of an interval is
logged and audited.
"""

import logging
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.channel.identity import activate
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.security import pki

log = logging.getLogger(__name__)

MAX_CSR_BYTES = 8 * 1024
EARLY_TOLERANCE_MAX = timedelta(hours=1)
MIN_INTERVAL_MAX = timedelta(minutes=10)


def early_tolerance(life: timedelta) -> timedelta:
    """How much earlier than two thirds of the lifetime a request is still accepted (the agent
    clock may run ahead): a tenth of the lifetime, at most an hour."""
    return min(EARLY_TOLERANCE_MAX, life / 10)


def min_interval(life: timedelta) -> timedelta:
    """Shortest time between two renewal requests of a node: a twelfth of the lifetime, at
    most 10 minutes (short lifetimes are for tests)."""
    return min(MIN_INTERVAL_MAX, life / 12)


def refusal_reason(
    cert: Certificate | None, newest_created_at: datetime | None, now: datetime
) -> str | None:
    """Why a renewal requested over a connection authenticated with ``cert`` is refused, or
    None when it may be issued. ``newest_created_at``: creation time of the node's newest
    certificate."""
    if cert is None or cert.status != CertificateStatus.ACTIVE.value:
        return "certificate_not_active"
    if cert.not_after <= now:
        return "certificate_expired"
    life = cert.not_after - cert.not_before
    if now < cert.not_before + life * 2 / 3 - early_tolerance(life):
        return "not_due"
    if newest_created_at is not None and now - newest_created_at < min_interval(life):
        return "too_soon"
    return None


async def lifetime(db: AsyncSession) -> timedelta:
    """Lifetime of newly issued node certificates (setting)."""
    seconds = await settings_store.get(db, settings_store.NODE_CERT_LIFETIME_SECONDS)
    return timedelta(seconds=seconds)


async def _active_node(db: AsyncSession, node_id: UUID) -> Node | None:
    node = await db.get(Node, node_id)
    if node is None or node.deleted_at is not None or node.status != NodeStatus.ACTIVE.value:
        return None
    return node


async def issue(
    db: AsyncSession,
    ca: pki.CaMaterial,
    node_id: UUID,
    certificate_id: UUID,
    csr_pem: str,
    now: datetime,
) -> pb.NewCertificate | None:
    """New pending certificate for the node from ``csr_pem`` (caller commits). None, with an
    audit entry, when the request is refused (see the module docstring), the CSR is invalid or
    the node is no longer active. ``certificate_id``: certificate of the connection."""
    node = await _active_node(db, node_id)
    if node is None:
        return None
    cert = await db.get(Certificate, certificate_id)
    if cert is not None and cert.node_id != node.id:
        cert = None
    newest = await db.scalar(
        select(func.max(Certificate.created_at)).where(Certificate.node_id == node.id)
    )
    reason = refusal_reason(cert, newest, now)
    if reason is None and len(csr_pem.encode("utf-8")) > MAX_CSR_BYTES:
        reason = "csr_invalid"
    issued = None
    if reason is None:
        try:
            issued = pki.issue_client_cert(
                ca, csr_pem, node.id, now=now, validity=await lifetime(db)
            )
        except pki.CertificateError:
            reason = "csr_invalid"
    if issued is None:
        log.warning("certificate renewal of node %s refused: %s", node.name, reason)
        await audit.record(
            db,
            action="node.certificate_issue",
            outcome="failure",
            target=f"node:{node.id}",
            detail={"name": node.name, "reason": reason},
            at=now,
        )
        return None
    await db.execute(
        update(Certificate)
        .where(
            Certificate.node_id == node.id,
            Certificate.status == CertificateStatus.PENDING.value,
        )
        .values(status=CertificateStatus.SUPERSEDED.value)
        .execution_options(synchronize_session=False)
    )
    db.add(
        Certificate(
            node_id=node.id,
            serial=issued.serial_hex,
            fingerprint_sha256=issued.fingerprint,
            not_before=issued.not_before,
            not_after=issued.not_after,
            status=CertificateStatus.PENDING.value,
            created_at=now,
        )
    )
    await db.flush()
    await audit.record(
        db,
        action="node.certificate_issue",
        target=f"node:{node.id}",
        detail={
            "name": node.name,
            "serial": issued.serial_hex,
            "not_after": issued.not_after.isoformat(),
        },
        at=now,
    )
    log.info("issued renewed certificate %s for node %s", issued.serial_hex, node.name)
    return pb.NewCertificate(
        certificate_pem=issued.cert_pem,
        serial=issued.serial_hex,
        not_after_unix_ms=int(issued.not_after.timestamp() * 1000),
    )


async def install(db: AsyncSession, node_id: UUID, serial_text: str, now: datetime) -> bool:
    """The agent installed the pending certificate ``serial_text``: activate it (caller
    commits). False when no pending certificate of the node has that serial."""
    node = await _active_node(db, node_id)
    serial = pki.parse_serial(serial_text)
    if node is None or serial is None:
        return False
    cert = await db.scalar(
        select(Certificate).where(
            Certificate.node_id == node.id,
            Certificate.serial == pki.serial_hex(serial),
            Certificate.status == CertificateStatus.PENDING.value,
        )
    )
    if cert is None:
        log.warning("node %s reported an unknown certificate as installed", node.name)
        return False
    if not await activate(db, node, cert.id, now):
        await db.rollback()
        return False
    return True
