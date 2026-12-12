"""Periodic checks of the nodes (every :data:`~.protocol.MONITOR_INTERVAL`).

- Reachability: a node is reachable while its channel is open and its last frame is younger
  than 90 seconds. A node unreachable for 10 minutes calls
  :func:`ferryway_central.alerts.node_unreachable` when it has no open alert of that event.
  The unreachable period starts 90 seconds after the last frame, but never before the monitor
  started (a restart of the central does not raise alerts for nodes that are reconnecting).
- Certificates: a node with an active certificate that should have been renewed by now calls
  :func:`ferryway_central.alerts.certificate_not_renewed` when it has no open alert of that
  event. Agents renew at two thirds of the lifetime, so the alert window is 14 days before
  expiry, or a sixth of the lifetime when that is shorter (short test lifetimes would otherwise
  alert before renewal is even due).
- Whether an alert is due is decided from the open alerts in the database, not from memory: a
  failed write is tried again on the next tick, and after an administrator closes an alert
  whose condition lasts, the next tick opens a new one.
- Both alerts are reconciled with the database on every tick: an open alert whose node is
  reachable again (or no longer active), or no longer has a late certificate, is closed. This
  also closes alerts left open by a previous run of the central.
- Expired certificates: an open connection whose certificate has expired is refused and
  closed (``Refused{UNKNOWN_NODE}``); the internal proxy refuses it on the next connection.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from ferryway_central import alerts, loops
from ferryway_central.channel import protocol
from ferryway_central.channel.identity import EXPIRED
from ferryway_central.channel.registry import ChannelHub
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.notify import service
from ferryway_central.notify.events import EventId
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)


def _node_of(key: str) -> UUID | None:
    """The node id of an alert key ``node:<id>``."""
    prefix, _, rest = key.partition(":")
    try:
        return UUID(rest) if prefix == "node" else None
    except ValueError:
        return None


def renewal_alert_before(cert: Certificate) -> timedelta:
    """Time before expiry from which an active certificate counts as not renewed."""
    return min(protocol.RENEWAL_ALERT_BEFORE, (cert.not_after - cert.not_before) / 6)


class Monitor:
    def __init__(self, runtime: Runtime, now: datetime | None = None) -> None:
        self.runtime = runtime
        self.started_at = now or utcnow()
        self._unreachable_since: dict[UUID, datetime] = {}
        self.stop = asyncio.Event()
        """Set by :func:`ferryway_central.loops.stop_task`: the loop ends after the current tick."""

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
            open_unreachable = await service.open_keys(db, EventId.NODE_UNREACHABLE)
            open_certs = await service.open_keys(db, EventId.CERTIFICATE_NOT_RENEWED)
        await self._close_expired(now)
        by_id = {node.id: node for node in nodes}
        to_alert = [
            node
            for node in nodes
            if self._unreachable_due(node, now) and alerts.node_key(node.id) not in open_unreachable
        ]
        for stale in set(self._unreachable_since) - set(by_id):
            self._unreachable_since.pop(stale, None)
        late_certs: dict[UUID, Certificate] = {}
        for cert in sorted(certs, key=lambda c: c.not_after):
            if cert.node_id in by_id:
                late_certs.setdefault(cert.node_id, cert)
        new_certs = [
            cert
            for node_id, cert in late_certs.items()
            if alerts.node_key(node_id) not in open_certs
        ]
        late = set(late_certs)
        # Open alerts whose condition is gone (also those left by a previous run).
        # A node revoked or deleted closes its alerts as "no longer monitored", not "resolved".
        removed_unreachable = {
            key
            for key in open_unreachable
            if (node_id := _node_of(key)) is None or node_id not in by_id
        }
        back_unreachable = {
            key
            for key in open_unreachable - removed_unreachable
            if (node_id := _node_of(key)) is not None and self.hub.reachable(node_id, now)
        }
        removed_certs = {key for key in open_certs if _node_of(key) not in by_id}
        renewed_certs = {key for key in open_certs - removed_certs if _node_of(key) not in late}
        changes = (
            to_alert,
            new_certs,
            removed_unreachable,
            back_unreachable,
            removed_certs,
            renewed_certs,
        )
        if not any(changes):
            return
        async with self.runtime.session_factory() as db:
            for node in to_alert:
                since = self._unreachable_since[node.id]
                log.warning(
                    "node %s (%s) unreachable since %s",
                    node.name,
                    node.id,
                    since.isoformat(timespec="seconds"),
                )
                await alerts.node_unreachable(db, node, since)
            for cert in new_certs:
                await alerts.certificate_not_renewed(db, by_id[cert.node_id], cert)
            for key in back_unreachable:
                await service.close_alert(db, EventId.NODE_UNREACHABLE, key, now=now)
            for key in removed_unreachable:
                await service.close_alert(db, EventId.NODE_UNREACHABLE, key, now=now, gone=True)
            for key in renewed_certs:
                await service.close_alert(db, EventId.CERTIFICATE_NOT_RENEWED, key, now=now)
            for key in removed_certs:
                await service.close_alert(
                    db, EventId.CERTIFICATE_NOT_RENEWED, key, now=now, gone=True
                )
            await db.commit()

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

    def _unreachable_due(self, node: Node, now: datetime) -> bool:
        """Track the unreachable period; True when it has lasted long enough for the alert."""
        if self.hub.reachable(node.id, now):
            since = self._unreachable_since.pop(node.id, None)
            if since is not None and now - since >= protocol.UNREACHABLE_ALERT_AFTER:
                log.info("node %s is reachable again", node.name)
            return False
        since = self._unreachable_since.get(node.id)
        if since is None:
            start = node.last_seen_at + protocol.REACHABLE_WINDOW if node.last_seen_at else now
            since = self._unreachable_since[node.id] = max(self.started_at, min(now, start))
        return now - since >= protocol.UNREACHABLE_ALERT_AFTER

    async def run(self, every: timedelta = protocol.MONITOR_INTERVAL) -> None:
        """Tick until :attr:`stop` is set (as a task); errors are logged and the loop goes on."""
        while not await loops.pause(self.stop, every):
            try:
                await self.tick()
            except Exception:
                log.exception("node monitor check failed")
