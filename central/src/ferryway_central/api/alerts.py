"""Alerts, notification channels and the health check.

- ``/alerts`` (every role): list, summary for the unread badge, detail with deliveries, mark
  read (each user's own state). Closing an alert by hand needs the admin role.
- ``/alerts/channels`` (admin only, also for reading): Telegram and webhook channels. Secret
  parameters are write-only: an empty value on update keeps the stored one, but only while the
  address (the whole webhook URL, the Telegram server URL) stays the same; otherwise
  ``secrets_required`` (owner decision of 11 Dec).
- ``/alerts/settings``: public web address for links and alert retention (every role reads,
  admins write).
- ``/health`` (no session): status only, for external monitors.
"""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    client_ip,
    require_admin,
    require_ready,
)
from ferryway_central.clock import utcnow
from ferryway_central.db.models import InstanceLease, Outcome, User
from ferryway_central.db.models_alerts import (
    Alert,
    AlertChannel,
    AlertDelivery,
    AlertRead,
    AlertStatus,
    ChannelKind,
    DeliveryKind,
    DeliveryStatus,
)
from ferryway_central.deps import get_keys
from ferryway_central.ids import uuid7
from ferryway_central.notify import catalog, channels, service
from ferryway_central.notify import settings as alert_settings
from ferryway_central.notify.channels import (
    ChannelError,
    EmailConfig,
    Header,
    TelegramConfig,
    WebhookConfig,
)
from ferryway_central.notify.events import EVENTS, EventId, Kind, Severity
from ferryway_central.notify.worker import Notifier
from ferryway_central.security.keys import KeySet

router = APIRouter(tags=["alerts"])
ready = [Depends(require_ready)]

Keys = Annotated[KeySet, Depends(get_keys)]
Name = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")]
SecretText = Annotated[str, Field(min_length=1, max_length=2048)]


def _not_found(what: str) -> ChannelError:
    return ChannelError(f"{what} not found", code="not_found", status=404)


# --- alerts ----------------------------------------------------------------------------------


class DeliveryOut(BaseModel):
    channel_id: UUID
    channel_name: str
    channel_kind: ChannelKind
    kind: DeliveryKind
    status: DeliveryStatus
    attempts: int
    last_error: str | None
    sent_at: datetime | None
    created_at: datetime


class AlertOut(BaseModel):
    id: UUID
    event: EventId
    severity: Severity
    kind: Kind
    status: AlertStatus
    params: dict[str, Any]
    node_id: UUID | None
    stack_id: UUID | None
    operation_id: UUID | None
    occurrences: int
    created_at: datetime
    last_seen_at: datetime
    closed_at: datetime | None
    closed_by: Literal["system", "gone", "user"] | None
    """``system``: the problem ended; ``gone``: what it is about is gone or no longer
    monitored; ``user``: an administrator closed it."""
    unread: bool
    delivery_failed: bool

    @classmethod
    def of(cls, row: Alert, *, unread: bool, failed: bool) -> "AlertOut":
        event = EVENTS[EventId(row.event)]
        closed_by: Literal["system", "gone", "user"] | None = None
        if row.closed_by is not None:
            closing = service.closing(row)
            closed_by = (
                "system" if closing == "resolved" else "gone" if closing == "gone" else "user"
            )
        return cls(
            id=row.id,
            event=event.id,
            severity=Severity(row.severity),
            kind=event.kind,
            status=AlertStatus(row.status),
            params=row.params,
            node_id=row.node_id,
            stack_id=row.stack_id,
            operation_id=row.operation_id,
            occurrences=row.occurrences,
            created_at=row.created_at,
            last_seen_at=row.last_seen_at,
            closed_at=row.closed_at,
            closed_by=closed_by,
            unread=unread,
            delivery_failed=failed,
        )


class AlertDetail(AlertOut):
    deliveries: list[DeliveryOut]


class AlertPage(BaseModel):
    items: list[AlertOut]
    has_more: bool


class AlertSummary(BaseModel):
    unread: int
    open: int
    open_by_severity: dict[Severity, int]


class EventOut(BaseModel):
    id: EventId
    severity: Severity
    kind: Kind


def _read_join(user: User) -> Any:
    return and_(AlertRead.alert_id == Alert.id, AlertRead.user_id == user.id)


async def _failed_ids(db: AsyncSession, ids: list[UUID]) -> set[UUID]:
    if not ids:
        return set()
    return set(
        await db.scalars(
            select(AlertDelivery.alert_id).where(
                AlertDelivery.alert_id.in_(ids),
                AlertDelivery.status == DeliveryStatus.FAILED.value,
            )
        )
    )


@router.get("/alerts", dependencies=ready)
async def list_alerts(
    user: CurrentUser,
    db: Db,
    state: Literal["open", "closed"] = "open",
    before: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> AlertPage:
    stmt = (
        select(Alert, AlertRead.id)
        .outerjoin(AlertRead, _read_join(user))
        .where(Alert.status == state)
        .order_by(Alert.id.desc())
        .limit(limit + 1)
    )
    if before is not None:
        stmt = stmt.where(Alert.id < before)
    rows = list(await db.execute(stmt))
    page = rows[:limit]
    failed = await _failed_ids(db, [a.id for a, _ in page])
    return AlertPage(
        items=[AlertOut.of(a, unread=r is None, failed=a.id in failed) for a, r in page],
        has_more=len(rows) > limit,
    )


@router.get("/alerts/summary", dependencies=ready)
async def alert_summary(user: CurrentUser, db: Db) -> AlertSummary:
    unread = await db.scalar(
        select(func.count())
        .select_from(Alert)
        .outerjoin(AlertRead, _read_join(user))
        .where(AlertRead.id.is_(None))
    )
    by_severity = {
        Severity(sev): int(count)
        for sev, count in await db.execute(
            select(Alert.severity, func.count())
            .where(Alert.status == AlertStatus.OPEN.value)
            .group_by(Alert.severity)
        )
    }
    return AlertSummary(
        unread=int(unread or 0), open=sum(by_severity.values()), open_by_severity=by_severity
    )


@router.get("/alerts/events", dependencies=ready)
async def list_events(_user: CurrentUser) -> list[EventOut]:
    return [EventOut(id=e.id, severity=e.severity, kind=e.kind) for e in EVENTS.values()]


async def _mark_read(db: AsyncSession, user: User, alert_ids: list[UUID]) -> None:
    """Insert the read marks that are missing; a mark written in parallel (two tabs, a double
    click) is kept as it is instead of failing on the unique index."""
    if not alert_ids:
        return
    dialect = db.get_bind().dialect.name
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    now = utcnow()
    for start in range(0, len(alert_ids), 500):
        rows = [
            {"id": uuid7(), "alert_id": a, "user_id": user.id, "created_at": now}
            for a in alert_ids[start : start + 500]
        ]
        await db.execute(
            insert(AlertRead)
            .values(rows)
            .on_conflict_do_nothing(index_elements=[AlertRead.alert_id, AlertRead.user_id])
        )


@router.post("/alerts/read-all", dependencies=ready)
async def read_all(user: CurrentUser, db: Db) -> AlertSummary:
    unread = await db.scalars(
        select(Alert.id).outerjoin(AlertRead, _read_join(user)).where(AlertRead.id.is_(None))
    )
    await _mark_read(db, user, list(unread))
    await db.commit()
    return await alert_summary(user, db)


async def _alert(db: AsyncSession, alert_id: UUID) -> Alert:
    row = await db.get(Alert, alert_id)
    if row is None:
        raise _not_found("alert")
    return row


async def _detail(db: AsyncSession, user: User, row: Alert) -> AlertDetail:
    read = await db.scalar(
        select(AlertRead.id).where(AlertRead.alert_id == row.id, AlertRead.user_id == user.id)
    )
    deliveries = [
        DeliveryOut(
            channel_id=d.channel_id,
            channel_name=name,
            channel_kind=ChannelKind(kind),
            kind=DeliveryKind(d.kind),
            status=DeliveryStatus(d.status),
            attempts=d.attempts,
            last_error=d.last_error,
            sent_at=d.sent_at,
            created_at=d.created_at,
        )
        for d, name, kind in await db.execute(
            select(AlertDelivery, AlertChannel.name, AlertChannel.kind)
            .join(AlertChannel, AlertChannel.id == AlertDelivery.channel_id)
            .where(AlertDelivery.alert_id == row.id)
            .order_by(AlertDelivery.created_at, AlertDelivery.id)
        )
    ]
    base = AlertOut.of(
        row,
        unread=read is None,
        failed=any(d.status == DeliveryStatus.FAILED for d in deliveries),
    )
    return AlertDetail(**base.model_dump(), deliveries=deliveries)


@router.get("/alerts/{alert_id:uuid}", dependencies=ready)
async def get_alert(alert_id: UUID, user: CurrentUser, db: Db) -> AlertDetail:
    return await _detail(db, user, await _alert(db, alert_id))


@router.post("/alerts/{alert_id:uuid}/read", dependencies=ready)
async def mark_read(alert_id: UUID, user: CurrentUser, db: Db) -> AlertDetail:
    row = await _alert(db, alert_id)
    exists = await db.scalar(
        select(AlertRead.id).where(AlertRead.alert_id == row.id, AlertRead.user_id == user.id)
    )
    if exists is None:
        await _mark_read(db, user, [row.id])
        await db.commit()
    return await _detail(db, user, row)


@router.post("/alerts/{alert_id:uuid}/close", dependencies=[*ready, Depends(require_admin)])
async def close_alert(alert_id: UUID, request: Request, admin: AdminUser, db: Db) -> AlertDetail:
    row = await _alert(db, alert_id)
    if not EVENTS[EventId(row.event)].lasting:
        raise ChannelError("only lasting alerts can be closed", code="not_lasting", status=409)
    # Locked like the system's own close, so a parallel close queues "resolved" only once.
    locked = await service.find_open(db, row.event, row.key, lock=True)
    if locked is None or locked.id != row.id:
        raise ChannelError("the alert is already closed", code="already_closed", status=409)
    await service.close(db, locked, by=str(admin.id))
    await audit.record(
        db,
        action="alert.close",
        actor=admin.id,
        actor_name=admin.username,
        target=f"alert:{row.id}",
        ip=client_ip(request),
        detail={"event": row.event},
    )
    await db.commit()
    return await _detail(db, admin, row)


# --- settings --------------------------------------------------------------------------------


class AlertSettings(BaseModel):
    web_url: str | None
    retention_days: int


class AlertSettingsPatch(Input):
    web_url: str | None = None
    retention_days: int | None = None


async def _settings(db: AsyncSession) -> AlertSettings:
    return AlertSettings(
        web_url=await settings_store.get(db, alert_settings.WEB_URL),
        retention_days=await settings_store.get(db, alert_settings.RETENTION_DAYS),
    )


@router.get("/alerts/settings", dependencies=ready)
async def get_alert_settings(_user: CurrentUser, db: Db) -> AlertSettings:
    return await _settings(db)


@router.patch("/alerts/settings", dependencies=[*ready, Depends(require_admin)])
async def update_alert_settings(
    body: AlertSettingsPatch, request: Request, admin: AdminUser, db: Db
) -> AlertSettings:
    changed = body.model_fields_set
    try:
        if "web_url" in changed:
            url = body.web_url.strip().rstrip("/") if body.web_url else None
            await settings_store.set_value(db, alert_settings.WEB_URL, url or None)
        if "retention_days" in changed and body.retention_days is not None:
            await settings_store.set_value(db, alert_settings.RETENTION_DAYS, body.retention_days)
    except settings_store.SettingValueError:
        raise ChannelError("invalid alert setting", code="channel_invalid") from None
    await audit.record(
        db,
        action="settings.alerts",
        actor=admin.id,
        actor_name=admin.username,
        ip=client_ip(request),
        detail={"changed": sorted(changed)},
    )
    await db.commit()
    return await _settings(db)


# --- channels --------------------------------------------------------------------------------


class HeaderIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=64)]
    value: Annotated[str, Field(max_length=1024)] | None = None
    """None keeps the stored value of the header with the same name."""


class TelegramIn(Input):
    token: SecretText | None = None
    chat_id: Annotated[str, Field(min_length=1, max_length=70)]
    api_url: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    """Omitted: the stored server (on create the public one); null: the public server."""


class WebhookIn(Input):
    """Omitted fields keep the stored values (on create: the defaults)."""

    url: SecretText | None = None
    method: Literal["POST", "PUT", "PATCH", "GET"] | None = None
    headers: Annotated[list[HeaderIn], Field(max_length=channels.MAX_HEADERS)] | None = None
    body_format: Literal["json", "form", "text"] | None = None
    body_template: Annotated[str, Field(max_length=channels.MAX_TEMPLATE)] | None = None
    hmac_secret: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    hmac_remove: bool = False


class EmailIn(Input):
    host: Annotated[str, Field(min_length=1, max_length=253)]
    port: Annotated[int, Field(ge=1, le=65535)] | None = None
    """Omitted: the usual port of ``security``."""
    security: Literal["starttls", "tls", "none"] = "starttls"
    username: Annotated[str, Field(min_length=1, max_length=254)] | None = None
    """None: the server asks for no sign-in."""
    password: Annotated[str, Field(min_length=1, max_length=1024)] | None = None
    """None keeps the stored one."""
    sender: Annotated[str, Field(min_length=3, max_length=254)]
    recipients: Annotated[
        list[Annotated[str, Field(min_length=3, max_length=254)]],
        Field(min_length=1, max_length=channels.MAX_RECIPIENTS),
    ]


class ChannelCommon(Input):
    enabled: bool = True
    language: Annotated[str, Field(min_length=2, max_length=8)] | None = None
    min_severity: Severity = Severity.MEDIUM
    events: Annotated[list[EventId], Field(max_length=len(EVENTS))] | None = None
    telegram: TelegramIn | None = None
    webhook: WebhookIn | None = None
    email: EmailIn | None = None


class ChannelIn(ChannelCommon):
    kind: ChannelKind
    name: Name


class ChannelPatch(Input):
    name: Name | None = None
    enabled: bool | None = None
    language: Annotated[str, Field(min_length=2, max_length=8)] | None = None
    min_severity: Severity | None = None
    events: Annotated[list[EventId], Field(max_length=len(EVENTS))] | None = None
    telegram: TelegramIn | None = None
    webhook: WebhookIn | None = None
    email: EmailIn | None = None


class ChannelOut(BaseModel):
    id: UUID
    name: str
    kind: ChannelKind
    enabled: bool
    language: str
    min_severity: Severity
    events: list[EventId] | None
    summary: dict[str, Any]
    last_sent_at: datetime | None
    last_error: str | None
    last_error_at: datetime | None
    failed_deliveries: int
    created_at: datetime
    updated_at: datetime


class TestResult(BaseModel):
    ok: bool
    error: str | None


async def _channel_out(db: AsyncSession, row: AlertChannel) -> ChannelOut:
    failed = await db.scalar(
        select(func.count())
        .select_from(AlertDelivery)
        .where(
            AlertDelivery.channel_id == row.id,
            AlertDelivery.status == DeliveryStatus.FAILED.value,
        )
    )
    return ChannelOut(
        id=row.id,
        name=row.name,
        kind=ChannelKind(row.kind),
        enabled=row.enabled,
        language=row.language,
        min_severity=Severity(row.min_severity),
        events=[EventId(e) for e in row.events] if row.events is not None else None,
        summary=row.summary,
        last_sent_at=row.last_sent_at,
        last_error=row.last_error,
        last_error_at=row.last_error_at,
        failed_deliveries=int(failed or 0),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _language(value: str) -> str:
    if value not in catalog.languages():
        raise ChannelError("unsupported language", code="channel_invalid")
    return value


def _moved() -> ChannelError:
    return ChannelError(
        "the destination changed: enter the stored secrets again", code="secrets_required"
    )


def _telegram(body: TelegramIn, stored: TelegramConfig | None) -> TelegramConfig:
    if "api_url" in body.model_fields_set:
        api_url = body.api_url or channels.TELEGRAM_API
    else:
        api_url = stored.api_url if stored else channels.TELEGRAM_API
    token = body.token
    if token is None and stored is not None:
        # The stored token only goes to the server address it was entered for.
        if channels.address(api_url) != channels.address(stored.api_url):
            raise _moved()
        token = stored.token
    if not token:
        raise ChannelError("the bot token is missing", code="secret_missing")
    return channels.validate_telegram(
        TelegramConfig(token=token, chat_id=body.chat_id, api_url=api_url)
    )


def _webhook(body: WebhookIn, stored: WebhookConfig | None) -> WebhookConfig:
    url = body.url or (stored.url if stored else None)
    if not url:
        raise ChannelError("the URL is missing", code="secret_missing")
    reused = False  # a header value or the signing secret comes from the stored settings
    headers: list[Header]
    if body.headers is None:
        headers = list(stored.headers) if stored else []
        reused = bool(headers)
    else:
        old_headers = {h.name.lower(): h.value for h in stored.headers} if stored else {}
        headers = []
        for header in body.headers:
            value = header.value
            if value is None:
                value = old_headers.get(header.name.lower())
                if value is None:
                    raise ChannelError("a header value is missing", code="channel_invalid")
                reused = True
            headers.append(Header(name=header.name, value=value))
    secret: str | None
    if body.hmac_remove:
        secret = None
    elif body.hmac_secret is not None:
        secret = body.hmac_secret
    else:
        secret = stored.hmac_secret if stored else None
        reused = reused or secret is not None
    # Stored secrets only go to the address they were entered for (owner decision of 11 Dec:
    # a changed address needs the secrets again; path and query are part of it).
    if stored is not None and reused and channels.address(url) != channels.address(stored.url):
        raise _moved()
    template = body.body_template
    if template is None:
        template = stored.body_template if stored else channels.DEFAULT_TEMPLATE
    return channels.validate_webhook(
        WebhookConfig(
            url=url,
            method=body.method or (stored.method if stored else "POST"),
            headers=headers,
            body_format=body.body_format or (stored.body_format if stored else "json"),
            body_template=template,
            hmac_secret=secret,
        )
    )


def _email(body: EmailIn, stored: EmailConfig | None) -> EmailConfig:
    port = body.port or channels.SMTP_PORTS[body.security]
    password = body.password
    if body.username is not None and password is None and stored and stored.password:
        # The stored password only goes to the server and user it was entered for.
        if (body.host.lower(), port, body.security, body.username) != (
            stored.host.lower(),
            stored.port,
            stored.security,
            stored.username,
        ):
            raise _moved()
        password = stored.password
    return channels.validate_email(
        EmailConfig(
            host=body.host,
            port=port,
            security=body.security,
            username=body.username,
            password=password,
            sender=body.sender,
            recipients=body.recipients,
        )
    )


def _config(
    kind: ChannelKind,
    telegram: TelegramIn | None,
    webhook: WebhookIn | None,
    email: EmailIn | None,
    stored: channels.Config | None,
) -> channels.Config | None:
    """New parameters from the request (None: unchanged)."""
    given = {
        ChannelKind.TELEGRAM: telegram is not None,
        ChannelKind.WEBHOOK: webhook is not None,
        ChannelKind.EMAIL: email is not None,
    }
    if any(present for other, present in given.items() if other != kind):
        raise ChannelError("fields of another kind of channel", code="channel_invalid")
    if kind == ChannelKind.EMAIL:
        if email is None:
            return None
        return _email(email, stored if isinstance(stored, EmailConfig) else None)
    if kind == ChannelKind.TELEGRAM:
        if telegram is None:
            return None
        return _telegram(telegram, stored if isinstance(stored, TelegramConfig) else None)
    if webhook is None:
        return None
    return _webhook(webhook, stored if isinstance(stored, WebhookConfig) else None)


async def _name_free(db: AsyncSession, name: str, own: UUID | None = None) -> None:
    other = await db.scalar(select(AlertChannel.id).where(AlertChannel.name == name))
    if other is not None and other != own:
        raise ChannelError("a channel with this name exists", code="channel_name_taken", status=409)


async def _channel(db: AsyncSession, channel_id: UUID) -> AlertChannel:
    row = await db.get(AlertChannel, channel_id)
    if row is None:
        raise _not_found("channel")
    return row


admin_only = [*ready, Depends(require_admin)]


@router.get("/alerts/channels", dependencies=admin_only)
async def list_channels(_admin: AdminUser, db: Db) -> list[ChannelOut]:
    rows = await db.scalars(select(AlertChannel).order_by(AlertChannel.name))
    return [await _channel_out(db, row) for row in rows]


@router.post("/alerts/channels", status_code=201, dependencies=admin_only)
async def create_channel(
    body: ChannelIn, request: Request, admin: AdminUser, db: Db, keys: Keys
) -> ChannelOut:
    await _name_free(db, body.name)
    cfg = _config(body.kind, body.telegram, body.webhook, body.email, None)
    if cfg is None:
        raise ChannelError("the channel parameters are missing", code="secret_missing")
    language = body.language
    if language is None:
        language = await settings_store.get(db, settings_store.LANGUAGE)
    row = AlertChannel(
        name=body.name,
        kind=body.kind.value,
        enabled=body.enabled,
        language=_language(language),
        min_severity=body.min_severity.value,
        events=[e.value for e in body.events] if body.events is not None else None,
    )
    channels.seal(keys.db_secrets, row, cfg)
    db.add(row)
    await db.flush()
    await audit.record(
        db,
        action="alert_channel.create",
        actor=admin.id,
        actor_name=admin.username,
        target=f"alert_channel:{row.id}",
        ip=client_ip(request),
        detail={"name": row.name, "kind": row.kind},
    )
    await db.commit()
    return await _channel_out(db, row)


@router.patch("/alerts/channels/{channel_id:uuid}", dependencies=admin_only)
async def update_channel(
    channel_id: UUID, body: ChannelPatch, request: Request, admin: AdminUser, db: Db, keys: Keys
) -> ChannelOut:
    row = await _channel(db, channel_id)
    changed = body.model_fields_set
    kind = ChannelKind(row.kind)
    if body.telegram or body.webhook or body.email:
        try:
            stored: channels.Config | None = channels.unseal(keys.db_secrets, row)
        except ChannelError:
            stored = None  # unreadable: every secret has to be entered again
        cfg = _config(kind, body.telegram, body.webhook, body.email, stored)
        if cfg is not None:
            channels.seal(keys.db_secrets, row, cfg)
    if body.name is not None and body.name != row.name:
        await _name_free(db, body.name, row.id)
        row.name = body.name
    if body.language is not None:
        row.language = _language(body.language)
    if body.min_severity is not None:
        row.min_severity = body.min_severity.value
    if "events" in changed:
        row.events = [e.value for e in body.events] if body.events is not None else None
    if body.enabled is not None and body.enabled != row.enabled:
        row.enabled = body.enabled
        if not body.enabled:
            await service.cancel_pending(db, row.id)
    row.updated_at = utcnow()
    await audit.record(
        db,
        action="alert_channel.update",
        actor=admin.id,
        actor_name=admin.username,
        target=f"alert_channel:{row.id}",
        ip=client_ip(request),
        detail={"name": row.name, "kind": row.kind, "changed": sorted(changed)},
    )
    await db.commit()
    return await _channel_out(db, row)


@router.delete("/alerts/channels/{channel_id:uuid}", status_code=204, dependencies=admin_only)
async def delete_channel(channel_id: UUID, request: Request, admin: AdminUser, db: Db) -> None:
    row = await _channel(db, channel_id)
    await audit.record(
        db,
        action="alert_channel.delete",
        actor=admin.id,
        actor_name=admin.username,
        target=f"alert_channel:{row.id}",
        ip=client_ip(request),
        detail={"name": row.name, "kind": row.kind},
    )
    await db.delete(row)
    await db.commit()


@router.post("/alerts/channels/{channel_id:uuid}/test", dependencies=admin_only)
async def test_channel(channel_id: UUID, request: Request, admin: AdminUser, db: Db) -> TestResult:
    row = await _channel(db, channel_id)
    name, kind = row.name, row.kind
    actor, actor_name = admin.id, admin.username
    await db.rollback()  # no transaction stays open during the request
    notifier: Notifier = request.app.state.notifier
    result = await notifier.send_test(channel_id)
    await audit.record(
        db,
        action="alert_channel.test",
        outcome=Outcome.SUCCESS if result.ok else Outcome.FAILURE,
        actor=actor,
        actor_name=actor_name,
        target=f"alert_channel:{channel_id}",
        ip=client_ip(request),
        detail={"name": name, "kind": kind, "error": result.error},
    )
    await db.commit()
    return TestResult(ok=result.ok, error=result.error)


# --- health ----------------------------------------------------------------------------------


def _health(status: str, code: int) -> JSONResponse:
    return JSONResponse({"status": status}, status_code=code, headers={"Cache-Control": "no-store"})


@router.get("/health", tags=["health"])
async def health(request: Request) -> JSONResponse:
    """For external monitors, without a session: 200 ``ok`` (or ``setup`` before the setup
    wizard has finished) when the database answers, this central holds the instance lease and
    its background tasks run; 503 ``unavailable`` otherwise. No names, counts or versions."""
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        return _health("unavailable", 503)
    try:
        async with runtime.session_factory() as db:
            lease = await db.get(InstanceLease, 1)
    except Exception:
        return _health("unavailable", 503)
    if lease is None or lease.holder != runtime.lease.holder:
        return _health("unavailable", 503)
    if any(task.done() for task in getattr(request.app.state, "background_tasks", [])):
        return _health("unavailable", 503)
    if not runtime.setup_completed:
        return _health("setup", 200)
    return _health("ok", 200)
