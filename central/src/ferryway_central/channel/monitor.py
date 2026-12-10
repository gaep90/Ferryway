"""Periodic checks of the nodes (every :data:`~.protocol.MONITOR_INTERVAL`).

- Reachability: a node is reachable while its channel is open and its last frame is younger
  than 90 seconds. A node unreachable for 10 minutes calls
  :func:`ferryway_central.alerts.node_unreachable`, once until it is reachable again. The
  unreachable period starts 90 seconds after the last frame, but never before the monitor
  started (a restart of the central does not raise alerts for nodes that are reconnecting).
- Certificates: an active certificate that should have been renewed by now calls
  :func:`ferryway_central.alerts.certificate_not_renewed`, once per certificate. Agents renew
  at two thirds of the lifetime, so the alert window is 14 days before expiry, or a sixth of
  the lifetime when that is shorter (short test lifetimes would otherwise alert before
  renewal is even due).
- Expired certificates: an open connection whose certificate has expired is refused and
  closed (``Refused{UNKNOWN_NODE}``); the internal proxy refuses it on the next connection.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from ferryway_central import alerts
from ferryway_central.channel import protocol
from ferryway_central.channel.identity import EXPIRED
from ferryway_central.channel.registry import ChannelHub
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)


def renewal_alert_before(cert: Certificate) -> timedelta:
    """Time before expiry from which an active certificate counts as not renewed."""
    return min(protocol.RENEWAL_ALERT_BEFORE, (cert.not_after - cert.not_before) / 6)


class Monitor:
    def __init__(self, runtime: Runtime, now: datetime | None = None) -> None:
        self.runtime = runtime
        self.started_at = now or utcnow()
        self._unreachable_since: dict[UUID, datetime] = {}
        self._alerted: set[UUID] = set()
        self._cert_alerted: set[UUID] = set()

    @property
    def hub(self) -> ChannelHub:
        return self.runtime.channels

    def unreachable_since(self, node_id: UUID) -> datetime | None:
        return self._unreachable_since.get(node_id)

    async def tick(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        async with self.runtime.session_factory() as db:
            nodes = list(
                await db.scalars(
                    select(Node).where(
                        Node.deleted_at.is_(None), Node.status == NodeStatus.ACTIVE.value
                    )
                )
            )
            certs = [
                cert
                for cert in await db.scalars(
                    select(Certificate).where(
                        Certificate.status == CertificateStatus.ACTIVE.value,
                        Certificate.not_after <= now + protocol.RENEWAL_ALERT_BEFORE,
                    )
                )
                if cert.not_after - now <= renewal_alert_before(cert)
            ]
        await self._close_expired(now)
        by_id = {node.id: node for node in nodes}
        for node in nodes:
            self._check_reachability(node, now)
        for stale in set(self._unreachable_since) - set(by_id):
            self._unreachable_since.pop(stale, None)
            self._alerted.discard(stale)
        for cert in certs:
            owner = by_id.get(cert.node_id)
            if owner is not None and cert.id not in self._cert_alerted:
                self._cert_alerted.add(cert.id)
                alerts.certificate_not_renewed(owner, cert)

    async def _close_expired(self, now: datetime) -> None:
        for conn in self.hub.connections():
            if conn.certificate_not_after is not None and conn.certificate_not_after <= now:
                log.warning(
                    "the certificate of node %s expired while connected: closing the channel",
                    conn.node_name,
                )
                await conn.close(
                    protocol.CLOSE_REFUSED,
                    EXPIRED.detail,
                    protocol.refused(EXPIRED.reason, EXPIRED.detail),
                )

    def _check_reachability(self, node: Node, now: datetime) -> None:
        if self.hub.reachable(node.id, now):
            if node.id in self._alerted:
                log.info("node %s is reachable again", node.name)
            self._unreachable_since.pop(node.id, None)
            self._alerted.discard(node.id)
            return
        since = self._unreachable_since.get(node.id)
        if since is None:
            start = node.last_seen_at + protocol.REACHABLE_WINDOW if node.last_seen_at else now
            since = self._unreachable_since[node.id] = max(self.started_at, min(now, start))
        if now - since >= protocol.UNREACHABLE_ALERT_AFTER and node.id not in self._alerted:
            self._alerted.add(node.id)
            alerts.node_unreachable(node, since)

    async def run(self, every: timedelta = protocol.MONITOR_INTERVAL) -> None:
        """Tick forever (as a task); errors are logged and the loop goes on."""
        while True:
            await asyncio.sleep(every.total_seconds())
            try:
                await self.tick()
            except Exception:
                log.exception("node monitor check failed")
