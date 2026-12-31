"""Raising and closing alerts, and the text of a message (no network I/O here).

Everything runs in the caller's transaction (the caller commits): an alert and its pending
deliveries are written together with the change that caused them. The delivery worker
(:mod:`ferryway_central.notify.worker`) sends them.

- Lasting event: at most one open alert per ``(event, key)``, held by a partial unique index.
  A repeat while open only counts (``occurrences``, ``last_seen_at``) and sends nothing.
- :func:`close_alert` closes it and queues a closing message for each channel that was sent
  the opening one; an opening message still waiting is cancelled instead. When that message
  was already on its way, the worker records it as sent and queues the closing one.
- The closing message says why (``closed_by``): ``system`` the condition ended ("resolved"),
  ``gone`` what the alert is about no longer exists or is no longer watched (a revoked or
  deleted node, a removed catalog destination: "no longer monitored"), a user id an
  administrator closed it ("closed by an administrator"; the problem may still be there).
- One-shot event: created closed, a message for each matching channel.
"""

import logging
from collections.abc import Mapping, Sequence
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
"""``closed_by`` of an alert closed because its condition ended."""
GONE = "gone"
"""``closed_by`` of an alert closed because its subject is gone or no longer monitored."""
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
    append: Mapping[str, Sequence[str]] | None = None,
) -> Alert:
    """Open (or count again) an alert; see the module docstring. ``append``: list parameters
    whose entries are added to those of the open alert (the last :data:`MAX_LIST` kept), under
    the alert's row lock, so parallel calls lose no entry."""
    ev = get_event(event)
    values = check_params(params or {})
    extra = check_params({k: list(v) for k, v in (append or {}).items()})
    now = now or utcnow()
    if ev.lasting:
        existing = await find_open(db, ev.id, key, lock=True)
        if existing is None:
            alert = Alert(
                event=ev.id.value,
                severity=ev.severity.value,
                key=key[:255],
                status=AlertStatus.OPEN.value,
                params={**values, **{k: v[-MAX_LIST:] for k, v in extra.items()}},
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
        if values or extra:
            merged = {**existing.params, **values}
            for k, entries in extra.items():
                before = merged.get(k)
                merged[k] = [*(before if isinstance(before, list) else []), *entries][-MAX_LIST:]
            existing.params = merged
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
    """Close an open alert and queue the closing messages (``by``: :data:`SYSTEM`,
    :data:`GONE` or the id of the administrator)."""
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
    db: AsyncSession,
    event: EventId | str,
    key: str,
    *,
    now: datetime | None = None,
    gone: bool = False,
) -> bool:
    """Close the open alert of ``(event, key)``, if any; True when one was closed. ``gone``:
    the subject no longer exists or is no longer monitored, so the condition did not end and
    the closing message says "no longer monitored" instead of "resolved"."""
    alert = await find_open(db, event, key, lock=True)
    if alert is None:
        return False
    await close(db, alert, by=GONE if gone else SYSTEM, now=now)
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


def operation_link(web_url: str | None, operation_id: UUID | None) -> str:
    """The operation page of the web app (``/activity/<id>``)."""
    return f"{web_url.rstrip('/')}/activity/{operation_id}" if web_url and operation_id else ""


def migration_link(web_url: str | None, migration_id: object) -> str:
    """The migration's page of the web app (``/migrations/<id>``)."""
    return f"{web_url.rstrip('/')}/migrations/{migration_id}" if web_url and migration_id else ""


def closing(alert: Alert) -> str:
    """Why a closed alert closed: ``resolved`` (the condition ended), ``gone`` (its subject
    is gone or no longer monitored) or ``user`` (an administrator closed it)."""
    if alert.closed_by in (None, SYSTEM):
        return "resolved"
    return "gone" if alert.closed_by == GONE else "user"


REASON_GROUPS = {
    EventId.BACKUP_FAILED: "backup",
    EventId.CATALOG_COPY_FAILED: "catalog",
    EventId.PORTAINER_BACKUP_FAILED: "portainer",
    EventId.INTEGRITY_CHECK_FAILED: "check",
    EventId.STACK_NOT_RESTARTED: "restore",
    EventId.RESTORE_TEST_FAILED: "restore_test",
    EventId.SECOND_COPY_FAILED: "second_copy",
    EventId.AGENT_OUTDATED: "agent_update",
    EventId.STACK_NEEDS_CHOICE: "stack_choice",
}
"""Events whose ``reason`` parameter (a fixed code) is explained in the message, and the
catalog group of the explanations."""
VARIANT_REASON_GROUPS = {(EventId.STACK_NOT_RESTARTED, "migration"): "migration"}
"""The group of an event's ``variant``, when its explanations differ from the event's own."""


def reason_line(language: str, alert: Alert, values: dict[str, str] | None = None) -> str:
    """What happened, from the alert's failure code (filled with ``values``, the alert's
    displayed parameters); empty when it has none."""
    event = EventId(alert.event)
    group = VARIANT_REASON_GROUPS.get(
        (event, str(alert.params.get("variant"))), REASON_GROUPS.get(event)
    )
    code = alert.params.get("reason")
    if group is None or not isinstance(code, str) or not code:
        return ""
    return catalog.reason(language, group, code, values)


def build_message(
    alert: Alert,
    *,
    language: str,
    resolved: bool,
    web_url: str | None,
    zone: ZoneInfo,
) -> Message:
    """The message of ``alert`` in ``language``: severity (or how it closed), title, what
    happened, the operation and the alert links. ``resolved``: the closing message, which says
    "resolved" only when the condition ended (see :func:`closing`)."""
    event = EventId(alert.event)
    values = display_values(alert.params, zone)
    how = closing(alert) if resolved else "open"
    variant = alert.params.get("variant")
    title = catalog.event_title(
        language,
        event,
        values,
        resolved=how == "resolved",
        variant=variant if isinstance(variant, str) else None,
    )
    if how == "resolved":
        head = catalog.text(language, "resolved")
    elif how == "gone":
        head = catalog.text(language, "closedGone")
    elif how == "user":
        head = catalog.text(language, "closedByUser")
    else:
        head = catalog.severity_label(language, Severity(alert.severity))
    lines = [f"{head} · {title}"]
    if how != "resolved" and (why := reason_line(language, alert, values)):
        lines.append(why)
    if op_url := operation_link(web_url, alert.operation_id):
        lines.append(catalog.text(language, "operation", {"link": op_url}))
    if mig_url := migration_link(web_url, (alert.params or {}).get("migration_id")):
        lines.append(catalog.text(language, "migration", {"link": mig_url}))
    url = link(web_url, alert.id)
    if url:
        lines.append(catalog.text(language, "details", {"link": url}))
    return Message(
        event=alert.event,
        severity=alert.severity,
        state=how if how in ("open", "resolved") else "closed",
        title=title,
        text="\n".join(lines),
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
