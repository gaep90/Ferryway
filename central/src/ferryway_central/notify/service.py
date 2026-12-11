"""Raising and closing alerts, and the text of a message (no network I/O here).

Everything runs in the caller's transaction (the caller commits): an alert and its pending
deliveries are written together with the change that caused them. The delivery worker
(:mod:`ferryway_central.notify.worker`) sends them.

- Lasting event: at most one open alert per ``(event, key)``, held by a partial unique index.
  A repeat while open only counts (``occurrences``, ``last_seen_at``) and sends nothing.
- :func:`close_alert` closes it and queues a "resolved" message for each channel that was sent
  the opening one; an opening message still waiting is cancelled instead. When that message
  was already on its way, the worker records it as sent and queues the "resolved" one.
- One-shot event: created closed, a message for each matching channel.
"""

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models_alerts import (
    Alert,
    AlertChannel,
    AlertDelivery,
    AlertStatus,
    DeliveryKind,
    DeliveryStatus,
)
from ferryway_central.notify import catalog
from ferryway_central.notify import settings as alert_settings
from ferryway_central.notify.events import Event, EventId, Severity
from ferryway_central.notify.events import get as get_event
from ferryway_central.notify.senders import Message

log = logging.getLogger(__name__)

SYSTEM = audit.SYSTEM
MAX_TEXT = 200
MAX_LIST = 50
TIME_PARAMS = frozenset({"since", "expires"})
"""Parameters holding an ISO 8601 UTC time, shown in the installation's time zone."""
_SECRET_MARKERS = (
    "password",
    "secret",
    "token",
    "credential",
    "definition",
    "environment",
    "variable",
    "log",
    "key",
)


class AlertParamsError(ValueError):
    """Alert parameters that are not safe values."""


def check_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """Only short strings, numbers, booleans, null and short lists of strings; keys that look
    like secrets, definitions or log lines are refused."""
    out: dict[str, Any] = {}
    for key, value in params.items():
        lowered = key.lower()
        if not key.isidentifier() or any(m in lowered for m in _SECRET_MARKERS):
            raise AlertParamsError(f"alert parameter not allowed: {key}")
        if isinstance(value, str):
            out[key] = value[:MAX_TEXT]
        elif value is None or isinstance(value, bool | int | float):
            out[key] = value
        elif isinstance(value, list | tuple) and all(isinstance(v, str) for v in value):
            out[key] = [v[:MAX_TEXT] for v in value[:MAX_LIST]]
        else:
            raise AlertParamsError(f"alert parameter {key} must be a plain value")
    return out


async def find_open(
    db: AsyncSession, event: EventId | str, key: str, *, lock: bool = False
) -> Alert | None:
    """The open alert of ``(event, key)``; ``lock`` holds its row until the transaction ends
    (``FOR UPDATE`` on PostgreSQL; SQLite write transactions are exclusive anyway)."""
    stmt = select(Alert).where(
        Alert.event == str(event), Alert.key == key, Alert.status == AlertStatus.OPEN.value
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def open_keys(db: AsyncSession, event: EventId) -> set[str]:
    """Keys of the open alerts of ``event``."""
    return set(
        await db.scalars(
            select(Alert.key).where(
                Alert.event == event.value, Alert.status == AlertStatus.OPEN.value
            )
        )
    )


def _matches(channel: AlertChannel, event: Event) -> bool:
    if not channel.enabled:
        return False
    if channel.events is not None and event.id.value not in channel.events:
        return False
    return event.severity.rank >= Severity(channel.min_severity).rank


async def _queue_open(db: AsyncSession, alert: Alert, event: Event, now: datetime) -> None:
    for channel in await db.scalars(select(AlertChannel).where(AlertChannel.enabled.is_(True))):
        if _matches(channel, event):
            db.add(
                AlertDelivery(
                    alert_id=alert.id,
                    channel_id=channel.id,
                    kind=DeliveryKind.OPEN.value,
                    status=DeliveryStatus.PENDING.value,
                    next_attempt_at=now,
                    created_at=now,
                )
            )
    await db.flush()


async def raise_alert(
    db: AsyncSession,
    event: EventId | str,
    key: str,
    params: Mapping[str, Any] | None = None,
    *,
    node_id: UUID | None = None,
    stack_id: UUID | None = None,
    operation_id: UUID | None = None,
    now: datetime | None = None,
) -> Alert:
    """Open (or count again) an alert; see the module docstring."""
    ev = get_event(event)
    values = check_params(params or {})
    now = now or utcnow()
    if ev.lasting:
        existing = await find_open(db, ev.id, key, lock=True)
        if existing is None:
            alert = Alert(
                event=ev.id.value,
                severity=ev.severity.value,
                key=key[:255],
                status=AlertStatus.OPEN.value,
                params=values,
                node_id=node_id,
                stack_id=stack_id,
                operation_id=operation_id,
                occurrences=1,
                last_seen_at=now,
                created_at=now,
            )
            try:
                async with db.begin_nested():
                    db.add(alert)
                    await db.flush()
            except IntegrityError:  # opened in parallel
                existing = await find_open(db, ev.id, key, lock=True)
                if existing is None:
                    raise
            else:
                await _queue_open(db, alert, ev, now)
                log.info("alert opened: %s (%s)", ev.id.value, alert.id)
                return alert
        existing.occurrences += 1
        existing.last_seen_at = now
        if values:
            existing.params = {**existing.params, **values}
        await db.flush()
        return existing
    alert = Alert(
        event=ev.id.value,
        severity=ev.severity.value,
        key=key[:255],
        status=AlertStatus.CLOSED.value,
        params=values,
        node_id=node_id,
        stack_id=stack_id,
        operation_id=operation_id,
        occurrences=1,
        last_seen_at=now,
        closed_at=now,
        closed_by=SYSTEM,
        created_at=now,
    )
    db.add(alert)
    await db.flush()
    await _queue_open(db, alert, ev, now)
    log.info("notice: %s (%s)", ev.id.value, alert.id)
    return alert


async def close(
    db: AsyncSession, alert: Alert, *, by: str = SYSTEM, now: datetime | None = None
) -> None:
    """Close an open alert and queue the "resolved" messages."""
    now = now or utcnow()
    alert.status = AlertStatus.CLOSED.value
    alert.closed_at = now
    alert.closed_by = by
    await db.flush()
    # Locked: the worker records a send under the same lock, so an opening message that was
    # being sent while the alert closed is seen either as sent here or as cancelled there.
    openings = list(
        await db.scalars(
            select(AlertDelivery)
            .where(
                AlertDelivery.alert_id == alert.id,
                AlertDelivery.kind == DeliveryKind.OPEN.value,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    for delivery in openings:
        if delivery.status == DeliveryStatus.PENDING.value:
            delivery.status = DeliveryStatus.CANCELLED.value
        elif delivery.status == DeliveryStatus.SENT.value:
            queue_resolved(db, alert, delivery.channel_id, now)
    await db.flush()
    log.info("alert closed: %s (%s)", alert.event, alert.id)


def queue_resolved(db: AsyncSession, alert: Alert, channel_id: UUID, now: datetime) -> None:
    db.add(
        AlertDelivery(
            alert_id=alert.id,
            channel_id=channel_id,
            kind=DeliveryKind.RESOLVED.value,
            status=DeliveryStatus.PENDING.value,
            next_attempt_at=now,
            created_at=now,
        )
    )


async def close_alert(
    db: AsyncSession, event: EventId | str, key: str, *, now: datetime | None = None
) -> bool:
    """Close the open alert of ``(event, key)``, if any; True when one was closed."""
    alert = await find_open(db, event, key, lock=True)
    if alert is None:
        return False
    await close(db, alert, now=now)
    return True


async def cancel_pending(db: AsyncSession, channel_id: UUID) -> None:
    """Drop the messages still waiting for a channel (disabled or deleted)."""
    await db.execute(
        update(AlertDelivery)
        .where(
            AlertDelivery.channel_id == channel_id,
            AlertDelivery.status == DeliveryStatus.PENDING.value,
        )
        .values(status=DeliveryStatus.CANCELLED.value)
    )


# --- message text ---------------------------------------------------------------------------


async def installation_zone(db: AsyncSession) -> ZoneInfo:
    name = await settings_store.get(db, settings_store.TIMEZONE)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _show(key: str, value: Any, zone: ZoneInfo) -> str:
    if value is None:
        return catalog.MISSING
    if isinstance(value, list):
        return ", ".join(value) if value else catalog.MISSING
    if key in TIME_PARAMS and isinstance(value, str):
        try:
            at = datetime.fromisoformat(value)
        except ValueError:
            return value
        return at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
    return str(value)


def display_values(params: Mapping[str, Any], zone: ZoneInfo) -> dict[str, str]:
    return {key: _show(key, value, zone) for key, value in params.items()}


def link(web_url: str | None, alert_id: UUID) -> str:
    return f"{web_url.rstrip('/')}/alerts/{alert_id}" if web_url else ""


def build_message(
    alert: Alert,
    *,
    language: str,
    resolved: bool,
    web_url: str | None,
    zone: ZoneInfo,
) -> Message:
    """The message of ``alert`` in ``language``: severity (or "resolved"), title, link."""
    event = EventId(alert.event)
    values = display_values(alert.params, zone)
    title = catalog.event_title(language, event, values, resolved=resolved)
    head = (
        catalog.text(language, "resolved")
        if resolved
        else catalog.severity_label(language, Severity(alert.severity))
    )
    url = link(web_url, alert.id)
    text = f"{head} · {title}"
    if url:
        text += "\n" + catalog.text(language, "details", {"link": url})
    return Message(
        event=alert.event,
        severity=alert.severity,
        state="resolved" if resolved else "open",
        title=title,
        text=text,
        node=str(alert.params.get("node") or ""),
        stack=str(alert.params.get("stack") or ""),
        link=url,
        alert_id=str(alert.id),
        time=(alert.closed_at if resolved and alert.closed_at else alert.created_at).isoformat(),
    )


def test_message(
    channel_name: str, *, language: str, web_url: str | None, now: datetime
) -> Message:
    title = catalog.text(language, "testTitle", {"channel": channel_name})
    return Message(
        event="test",
        severity=Severity.INFO.value,
        state="test",
        title=title,
        text=title,
        link=web_url.rstrip("/") if web_url else "",
        time=now.isoformat(),
    )


async def web_url(db: AsyncSession) -> str | None:
    return await settings_store.get(db, alert_settings.WEB_URL)
