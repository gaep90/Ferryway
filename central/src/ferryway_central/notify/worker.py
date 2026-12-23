"""The delivery worker and the periodic alert checks (one task, started by the lifespan).

- Every :data:`DELIVERY_EVERY`: due pending deliveries, oldest first, at most
  :data:`BATCH` per run; a channel that times out or cannot be reached is left out of the rest
  of the run. A failure is retried after :data:`RETRY_WAITS` (1 attempt plus 3
  retries, growing waits; specification: 3 retries with growing waits); Telegram's
  ``retry_after`` is honoured when longer, up to :data:`MAX_RETRY_AFTER`. After the last
  attempt the delivery is ``failed`` and stays marked in the web app. A message for a channel
  that is disabled or gone is cancelled. Delivery is at least once: a central stopped between
  a send and the commit sends that message again after the restart.
- Every :data:`CHECK_EVERY`: operations whose outcome has been unknown for more than
  :data:`UNKNOWN_AFTER` raise ``operation_unknown``; the alert closes when the operation leaves
  ``unknown``. Fast reads are left out: they have no journal and go unknown on every disconnect.
- With the same period, open ``stack_running_on_two_nodes`` alerts are closed once the last
  inventory of the node the stack left shows nothing of it running, or its claim is closed; one
  is opened when that inventory shows it running and its last stop did not succeed (the restore
  service opens it at the stop's end: this covers an alert that was lost there).
- Both checks read first: with nothing to change they never take SQLite's write lock.
- Every :data:`PURGE_EVERY`: closed alerts older than the retention setting are deleted with
  their deliveries and read marks (audited as ``alerts.purge``).
"""

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import ColumnElement, CursorResult, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import alerts, audit, loops, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Node, Operation, OperationStatus, Stack
from ferryway_central.db.models_alerts import (
    Alert,
    AlertChannel,
    AlertDelivery,
    AlertStatus,
    DeliveryKind,
    DeliveryStatus,
)
from ferryway_central.db.models_restore import ClaimKind, StackKeyClaim, remnant_runs
from ferryway_central.notify import service
from ferryway_central.notify import settings as alert_settings
from ferryway_central.notify.channels import ChannelError, Config, unseal
from ferryway_central.notify.events import EventId
from ferryway_central.notify.events import get as get_event
from ferryway_central.notify.senders import Message, Result, Sender
from ferryway_central.operations import store as op_store
from ferryway_central.recovery import hold
from ferryway_central.restores import remnants
from ferryway_central.security.keys import KeySet

log = logging.getLogger(__name__)

DELIVERY_EVERY = timedelta(seconds=5)
CHECK_EVERY = timedelta(minutes=1)
PURGE_EVERY = timedelta(hours=1)
BATCH = 20
RETRY_WAITS = (timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=8))
MAX_ATTEMPTS = 1 + len(RETRY_WAITS)
MAX_RETRY_AFTER = timedelta(hours=1)
CLAIM = timedelta(minutes=1)
"""A delivery being sent is not due again before this (longer than the request timeout)."""
UNKNOWN_AFTER = timedelta(hours=1)
SLOW_ERRORS = frozenset({"timeout", "unreachable"})
"""Failures after which a channel's other messages wait for the next run."""
FAST_READS = op_store.FAST_TYPES
"""Operation types without a journal on the agent (stage 4): never alerted as unknown."""


def unknown_since(op: type[Operation]) -> ColumnElement[datetime]:
    """When an operation became ``unknown``: long operations (stage 6) keep ``unknown_since``
    and no ``finished_at``; fast reads set ``finished_at`` when they go unknown."""
    return func.coalesce(op.unknown_since, op.finished_at)


def _since(op: Operation) -> str | None:
    at = op.unknown_since or op.finished_at
    return at.isoformat() if at else None


def _runs(claim: StackKeyClaim) -> bool:
    """The last inventory shows the remnant running, or able to start by itself."""
    return remnant_runs((claim.detail or {}).get("containers") or [])


def operation_key(op_id: UUID) -> str:
    return f"operation:{op_id}"


@dataclass
class Notifier:
    session_factory: async_sessionmaker[AsyncSession]
    keys: Callable[[], KeySet | None]
    """The current key set (None in setup mode)."""
    sender: Sender = field(default_factory=Sender)
    last_run_at: datetime | None = None
    _last_check: datetime | None = None
    _last_purge: datetime | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    """Set by :func:`ferryway_central.loops.stop_task`: the loop ends after the current send."""

    # --- deliveries ---------------------------------------------------------------------

    async def deliver_due(self, now: datetime | None = None) -> int:
        """Send the due deliveries, at most :data:`BATCH`; returns how many were attempted. A
        channel that times out or cannot be reached is not tried again in the same run: its
        other messages wait for the next run, and the due list is read again without that
        channel, so a burst of messages for a dead channel does not hold up the others."""
        now = now or utcnow()
        key_set = self.keys()
        if key_set is None:
            return 0
        attempted = 0
        slow: set[UUID] = set()
        seen: set[UUID] = set()
        while attempted < BATCH and not self.stop.is_set():
            stmt = (
                select(AlertDelivery.id, AlertDelivery.channel_id)
                .where(
                    AlertDelivery.status == DeliveryStatus.PENDING.value,
                    AlertDelivery.next_attempt_at <= now,
                )
                .order_by(AlertDelivery.created_at, AlertDelivery.id)
                .limit(BATCH - attempted)
            )
            if slow:
                stmt = stmt.where(AlertDelivery.channel_id.not_in(slow))
            if seen:
                stmt = stmt.where(AlertDelivery.id.not_in(seen))
            async with read_session(self.session_factory) as db:
                due = list(await db.execute(stmt))
            if not due:
                break
            newly_slow = False
            for delivery_id, channel_id in due:
                if self.stop.is_set():
                    break
                seen.add(delivery_id)
                if channel_id in slow:
                    continue
                attempted += 1
                try:
                    result = await self._deliver(delivery_id, channel_id, key_set, now)
                except Exception:
                    log.exception("alert delivery %s failed unexpectedly", delivery_id)
                    continue
                if result is not None and result.error in SLOW_ERRORS:
                    slow.add(channel_id)
                    newly_slow = True
            if not newly_slow:
                break  # nothing was skipped: the due list held everything it could
        return attempted

    async def _deliver(
        self, delivery_id: UUID, channel_id: UUID, key_set: KeySet, now: datetime
    ) -> Result | None:
        """Claim, prepare, send and record one delivery; None when there was nothing to send."""
        async with self.session_factory() as db:
            # Claim it: a parallel run (or a second call) skips a delivery being sent.
            claimed = await db.execute(
                update(AlertDelivery)
                .where(
                    AlertDelivery.id == delivery_id,
                    AlertDelivery.status == DeliveryStatus.PENDING.value,
                    AlertDelivery.next_attempt_at <= now,
                )
                .values(next_attempt_at=now + CLAIM)
            )
            await db.commit()
            assert isinstance(claimed, CursorResult)
            if claimed.rowcount != 1:
                return None
            try:
                prepared = await self._prepare(db, delivery_id, key_set)
            except Exception:
                # Counted as a failed attempt, so it ends as failed instead of coming back
                # after every claim.
                log.exception("alert message %s could not be prepared", delivery_id)
                prepared = Result(False, "other")
        if prepared is None:
            return None
        if isinstance(prepared, Result):
            result = prepared
        else:
            cfg, message = prepared
            result = await self.sender.send(cfg, message)
        async with self.session_factory() as db:  # a fresh session: the first may be broken
            await self._record(db, delivery_id, channel_id, result, now)
        return result

    async def _prepare(
        self, db: AsyncSession, delivery_id: UUID, key_set: KeySet
    ) -> tuple[Config, Message] | Result | None:
        """The parameters and the message of a claimed delivery; a failure result when the
        parameters cannot be read; None when it was cancelled (channel or alert gone)."""
        delivery = await db.get(AlertDelivery, delivery_id)
        if delivery is None:
            return None
        channel = await db.get(AlertChannel, delivery.channel_id)
        alert = await db.get(Alert, delivery.alert_id)
        if channel is None or alert is None or not channel.enabled:
            delivery.status = DeliveryStatus.CANCELLED.value
            await db.commit()
            return None
        message = service.build_message(
            alert,
            language=channel.language,
            resolved=delivery.kind == DeliveryKind.RESOLVED.value,
            web_url=await service.web_url(db),
            zone=await service.installation_zone(db),
        )
        try:
            cfg = unseal(key_set.db_secrets, channel)
        except ChannelError as err:
            return Result(False, err.code)
        finally:
            await db.rollback()  # no transaction stays open during the request
        return cfg, message

    async def _record(
        self,
        db: AsyncSession,
        delivery_id: UUID,
        channel_id: UUID,
        result: Result,
        now: datetime,
    ) -> None:
        # Lock order as in a channel update or deletion: the channel, then its deliveries.
        # "No key update" leaves the key-share lock that a new delivery row takes compatible.
        # The delivery is locked like the openings in service.close (see the cancelled case).
        channel = await db.get(
            AlertChannel,
            channel_id,
            populate_existing=True,
            with_for_update={"key_share": True},
        )
        delivery = await db.get(
            AlertDelivery, delivery_id, populate_existing=True, with_for_update=True
        )
        if delivery is None:
            await db.commit()
            return
        if delivery.status == DeliveryStatus.CANCELLED.value:
            # Cancelled while it was on its way (the alert closed, or the channel was switched
            # off). A message that went out is recorded as sent, and the "resolved" message the
            # close could not queue yet follows it.
            if result.ok:
                self._sent(delivery, channel, now)
                alert = await db.get(Alert, delivery.alert_id, populate_existing=True)
                if (
                    delivery.kind == DeliveryKind.OPEN.value
                    and alert is not None
                    and alert.status == AlertStatus.CLOSED.value
                    and get_event(alert.event).lasting
                    and channel is not None
                    and channel.enabled
                ):
                    service.queue_resolved(db, alert, channel.id, now)
            await db.commit()
            return
        if delivery.status != DeliveryStatus.PENDING.value:
            await db.commit()
            return
        if result.ok:
            self._sent(delivery, channel, now)
        else:
            delivery.attempts += 1
            delivery.last_error = result.error
            if channel is not None:
                channel.last_error = result.error
                channel.last_error_at = now
            if delivery.attempts >= MAX_ATTEMPTS:
                delivery.status = DeliveryStatus.FAILED.value
                log.warning(
                    "alert message %s not delivered after %d attempts: %s",
                    delivery.id,
                    delivery.attempts,
                    result.error,
                )
            else:
                wait = RETRY_WAITS[delivery.attempts - 1]
                after = result.retry_after
                if after is not None and math.isfinite(after) and after > 0:
                    capped = min(after, MAX_RETRY_AFTER.total_seconds())
                    wait = max(wait, timedelta(seconds=capped))
                delivery.next_attempt_at = now + wait
        await db.commit()

    @staticmethod
    def _sent(delivery: AlertDelivery, channel: AlertChannel | None, now: datetime) -> None:
        delivery.attempts += 1
        delivery.status = DeliveryStatus.SENT.value
        delivery.sent_at = now
        delivery.last_error = None
        if channel is not None:
            channel.last_sent_at = now

    async def send_test(self, channel_id: UUID, now: datetime | None = None) -> Result:
        """One attempt, no retry, nothing stored but the channel's last result."""
        now = now or utcnow()
        key_set = self.keys()
        if key_set is None:
            return Result(False, "other")
        async with self.session_factory() as db:
            channel = await db.get(AlertChannel, channel_id)
            if channel is None:
                return Result(False, "other")
            try:
                cfg = unseal(key_set.db_secrets, channel)
            except ChannelError as err:
                return Result(False, err.code)
            message: Message = service.test_message(
                channel.name, language=channel.language, web_url=await service.web_url(db), now=now
            )
        return await self.sender.send(cfg, message)

    # --- checks ---------------------------------------------------------------------------

    async def check_unknown_operations(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        overdue = (
            Operation.status == OperationStatus.UNKNOWN.value,
            Operation.type.not_in(FAST_READS),
            unknown_since(Operation) <= now - UNKNOWN_AFTER,
        )
        async with read_session(self.session_factory) as db:
            ids = await db.scalars(
                select(Operation.id).join(Node, Node.id == Operation.node_id).where(*overdue)
            )
            if {operation_key(i) for i in ids} == await service.open_keys(
                db, EventId.OPERATION_UNKNOWN
            ):
                return
        async with self.session_factory() as db:
            late = list(
                await db.execute(
                    select(Operation, Node.name, Stack.name)
                    .join(Node, Node.id == Operation.node_id)
                    .outerjoin(Stack, Stack.id == Operation.stack_id)
                    .where(*overdue)
                )
            )
            late_keys = set()
            for op, node_name, stack_name in late:
                key = operation_key(op.id)
                late_keys.add(key)
                if await service.find_open(db, EventId.OPERATION_UNKNOWN, key) is None:
                    await service.raise_alert(
                        db,
                        EventId.OPERATION_UNKNOWN,
                        key,
                        {
                            "operation": op.type,
                            "operation_id": str(op.id),
                            "node": node_name,
                            "stack": stack_name,
                            "since": _since(op),
                        },
                        node_id=op.node_id,
                        stack_id=op.stack_id,
                        operation_id=op.id,
                        now=now,
                    )
            for key in await service.open_keys(db, EventId.OPERATION_UNKNOWN) - late_keys:
                await service.close_alert(db, EventId.OPERATION_UNKNOWN, key, now=now)
            await db.commit()

    async def check_two_nodes(self, now: datetime | None = None) -> None:
        """Close the ``stack_running_on_two_nodes`` alerts whose condition ended without a stop
        by the central: stopped or removed by hand ("resolved"), or the claim was closed for
        another reason, such as "Forget" ("no longer monitored"). Open the ones nobody recorded:
        the last inventory shows the stack running on a node it left and its last stop there did
        not succeed."""
        now = now or utcnow()
        async with read_session(self.session_factory) as db:
            if not await self._ended_on_left_node(db) and not await self._on_two_nodes(db, now):
                return
        async with self.session_factory() as db:  # looked at again: this one writes
            for alert, gone in await self._ended_on_left_node(db):
                await service.close_alert(db, alert.event, alert.key, now=now, gone=gone)
            for claim, stop in await self._on_two_nodes(db, now):
                stack = await db.get(Stack, claim.stack_id)
                node = await db.get(Node, claim.node_id)
                if stack is not None:
                    await alerts.stack_running_on_two_nodes(
                        db, stack, claim.node_id, node.name if node else None, stop.id
                    )
            await db.commit()

    @staticmethod
    async def _ended_on_left_node(db: AsyncSession) -> list[tuple[Alert, bool]]:
        """The open alerts to close, and whether the stack is just no longer monitored."""
        out: list[tuple[Alert, bool]] = []
        for alert in await db.scalars(
            select(Alert).where(
                Alert.event == EventId.STACK_RUNNING_ON_TWO_NODES.value,
                Alert.status == AlertStatus.OPEN.value,
            )
        ):
            claim = await db.scalar(
                select(StackKeyClaim)
                .where(
                    StackKeyClaim.stack_id == alert.stack_id,
                    StackKeyClaim.node_id == alert.node_id,
                    StackKeyClaim.kind == ClaimKind.REMNANT.value,
                )
                .order_by(StackKeyClaim.closed_at.is_(None).desc(), StackKeyClaim.closed_at.desc())
                .limit(1)
            )
            if claim is not None and claim.closed_at is None:
                if not _runs(claim):
                    out.append((alert, False))
            else:
                out.append((alert, claim is None or claim.closed_reason != "gone"))
        return out

    @staticmethod
    async def _on_two_nodes(
        db: AsyncSession, now: datetime
    ) -> list[tuple[StackKeyClaim, Operation]]:
        """The claims whose stack runs on the node it left after a stop that did not succeed,
        with that stop, when no alert says so. None while the central is held after a recovery
        (stage 11: it leaves the stack running and says so with its own alert), nor after an
        administrator closed the alert of that same stop."""
        out: list[tuple[StackKeyClaim, Operation]] = []
        for claim in await db.scalars(
            select(StackKeyClaim).where(
                StackKeyClaim.kind == ClaimKind.REMNANT.value, StackKeyClaim.closed_at.is_(None)
            )
        ):
            if not _runs(claim):
                continue
            stop = await remnants.last_stop(db, claim)
            if stop is None or not remnants.not_stopped(stop, now):
                continue
            last = await db.scalar(
                select(Alert)
                .where(
                    Alert.event == EventId.STACK_RUNNING_ON_TWO_NODES.value,
                    Alert.key == alerts.two_nodes_key(claim.stack_id, claim.node_id),
                )
                .order_by(Alert.status.desc(), Alert.closed_at.desc())  # an open one first
                .limit(1)
            )
            if last is not None and (
                last.status == AlertStatus.OPEN.value
                or (
                    last.closed_by not in (service.SYSTEM, service.GONE)
                    and last.params.get("operation_id") == str(stop.id)
                )
            ):
                continue
            out.append((claim, stop))
        return out if out and await hold.state(db) is None else []

    async def purge(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        async with self.session_factory.begin() as db:
            days = await settings_store.get(db, alert_settings.RETENTION_DAYS)
            result = await db.execute(
                delete(Alert).where(
                    Alert.status == AlertStatus.CLOSED.value,
                    Alert.closed_at < now - timedelta(days=days),
                )
            )
            assert isinstance(result, CursorResult)
            count = int(result.rowcount)
            if count:
                await audit.record(
                    db,
                    action="alerts.purge",
                    at=now,
                    detail={"alerts": count, "retention_days": days},
                )
        return count

    # --- loop -----------------------------------------------------------------------------

    async def tick(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        self.last_run_at = now
        if self._last_check is None or now - self._last_check >= CHECK_EVERY:
            self._last_check = now
            await self.check_unknown_operations(now)
            await self.check_two_nodes(now)
        if self._last_purge is None or now - self._last_purge >= PURGE_EVERY:
            self._last_purge = now
            await self.purge(now)
        await self.deliver_due(now)

    async def run(self, every: timedelta = DELIVERY_EVERY) -> None:
        """Tick until :attr:`stop` is set (as a task); errors are logged and the loop goes on."""
        while not await loops.pause(self.stop, every):
            try:
                await self.tick()
            except Exception:
                log.exception("alert worker run failed")
