"""Alerts without the HTTP API: events table, message catalog, raising and closing (dedupe),
channel filters, the delivery worker against a local fake receiver (webhook and Telegram),
retries, the unknown-operation check, purge, and the heartbeat ping. SQLite and PostgreSQL."""

import asyncio
import contextlib
import gc
import hashlib
import hmac
import json
import logging
import os
import socket
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx2 as httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import alerts, audit, clock, loops, settings_store
from ferryway_central.db.models import (
    AuditEntry,
    Node,
    Operation,
    OperationStatus,
    Role,
    Stack,
    User,
)
from ferryway_central.db.models_alerts import (
    Alert,
    AlertChannel,
    AlertDelivery,
    AlertRead,
    AlertStatus,
    DeliveryStatus,
)
from ferryway_central.notify import catalog, channels, ping, senders, service
from ferryway_central.notify import settings as alert_settings
from ferryway_central.notify.channels import Header, TelegramConfig, WebhookConfig
from ferryway_central.notify.events import EVENTS, EventId, Kind, Severity
from ferryway_central.notify.senders import Message, Result, Sender
from ferryway_central.notify.worker import MAX_ATTEMPTS, RETRY_WAITS, Notifier
from ferryway_central.security.keys import KeySet
from tests.fake_receiver import Reply, fake_receiver

Factory = async_sessionmaker[AsyncSession]
T0 = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
TOKEN = "123456789:test-only-telegram-token-AAAA"  # noqa: S105 - fake test value
HEADER_SECRET = "test-only-header-value-77"  # noqa: S105 - fake test value
HMAC_SECRET = "test-only-hmac-secret-0123456789"  # noqa: S105 - fake test value
KEYS = KeySet(os.urandom(32))


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hooks that read the clock see T0."""
    monkeypatch.setattr(clock, "_source", lambda: T0)


@pytest.fixture
def notifier(session_factory: Factory) -> Notifier:
    return Notifier(session_factory, lambda: KEYS)


async def add_channel(
    factory: Factory,
    cfg: channels.Config,
    *,
    name: str = "channel-example",
    language: str = "en",
    min_severity: Severity = Severity.MEDIUM,
    events: list[str] | None = None,
    enabled: bool = True,
) -> AlertChannel:
    kind = "telegram" if isinstance(cfg, TelegramConfig) else "webhook"
    row = AlertChannel(
        name=name,
        kind=kind,
        enabled=enabled,
        language=language,
        min_severity=min_severity.value,
        events=events,
    )
    channels.seal(KEYS.db_secrets, row, channels.validate(row.kind, cfg))  # type: ignore[arg-type]
    async with factory.begin() as db:
        db.add(row)
    return row


def webhook(url: str, **kwargs: Any) -> WebhookConfig:
    return WebhookConfig(url=url + "/hook?k=test-only-query", **kwargs)


async def raise_(
    factory: Factory, event: EventId, key: str, now: datetime = T0, **params: Any
) -> Alert:
    async with factory.begin() as db:
        return await service.raise_alert(db, event, key, params, now=now)


async def close_(factory: Factory, event: EventId, key: str, now: datetime) -> bool:
    async with factory.begin() as db:
        return await service.close_alert(db, event, key, now=now)


async def deliveries(factory: Factory) -> list[AlertDelivery]:
    async with factory() as db:
        return list(await db.scalars(select(AlertDelivery).order_by(AlertDelivery.created_at)))


# --- events and catalog ------------------------------------------------------------------------


def test_events_table() -> None:
    assert len(EVENTS) == 27
    counts: dict[Severity, int] = {}
    for event in EVENTS.values():
        counts[event.severity] = counts.get(event.severity, 0) + 1
    assert counts == {
        Severity.CRITICAL: 4,
        Severity.HIGH: 13,
        Severity.MEDIUM: 6,
        Severity.LOW: 2,
        Severity.INFO: 2,
    }
    assert [e.id for e in EVENTS.values() if e.kind == Kind.ONE_SHOT] == [
        EventId.STACK_RUNNING_ON_LEFT_NODE,
        EventId.MIGRATION_ROLLED_BACK,
        EventId.STACK_NEEDS_CHOICE,
        EventId.STACK_SCHEDULED,
        EventId.ROUND_SUMMARY,
    ]
    assert EVENTS[EventId.NODE_UNREACHABLE].severity == Severity.HIGH
    assert EVENTS[EventId.STACK_NOT_RESTARTED].severity == Severity.CRITICAL
    assert EVENTS[EventId.STACK_RUNNING_ON_TWO_NODES].severity == Severity.CRITICAL


def test_catalog_has_every_event_in_every_language() -> None:
    assert catalog.languages()[0] == "en" and "it" in catalog.languages()
    for language in catalog.languages():
        for event in EVENTS:
            for part in ("title", "resolved"):
                en = catalog._lookup("en", "events", event.value, part)
                text = catalog._lookup(language, "events", event.value, part)
                assert text.strip()
                assert catalog.placeholders(text) == catalog.placeholders(en), (language, event)
        for severity in Severity:
            assert catalog.severity_label(language, severity)
    assert catalog.event_title("it", EventId.NODE_UNREACHABLE, {"node": "n1"}, resolved=True)


def test_params_must_be_safe_values() -> None:
    assert service.check_params({"stack": "s" * 500, "n": 3, "list": ["a"]}) == {
        "stack": "s" * service.MAX_TEXT,
        "n": 3,
        "list": ["a"],
    }
    for bad in ({"password": "x"}, {"api_token": "x"}, {"definition": "x"}, {"log_line": "x"}):
        with pytest.raises(service.AlertParamsError):
            service.check_params(bad)
    with pytest.raises(service.AlertParamsError):
        service.check_params({"nested": {"a": 1}})


# --- raising, dedupe, closing --------------------------------------------------------------


async def test_lasting_alert_dedupe_and_resolved_message(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as rx:
        channel = await add_channel(session_factory, webhook(rx.url))
        first = await raise_(
            session_factory,
            EventId.BACKUP_FAILED,
            "stack:a",
            stack="app-example",
            node="node-example",
        )
        again = await raise_(
            session_factory,
            EventId.BACKUP_FAILED,
            "stack:a",
            T0 + timedelta(hours=1),
            stack="app-example",
            node="node-example",
        )
        assert again.id == first.id and again.occurrences == 2
        assert len(await deliveries(session_factory)) == 1  # one message while it lasts
        assert await notifier.deliver_due(T0 + timedelta(hours=1)) == 1
        assert len(rx.requests) == 1
        body = rx.requests[0].json()
        assert body["state"] == "open" and body["severity"] == "high"
        assert body["title"] == "Backup of app-example on node-example failed"
        assert body["message"].startswith("High · Backup of app-example")
        assert rx.requests[0].path == "/hook?k=test-only-query"

        assert await close_(
            session_factory, EventId.BACKUP_FAILED, "stack:a", T0 + timedelta(hours=2)
        )
        assert not await close_(
            session_factory, EventId.BACKUP_FAILED, "stack:a", T0 + timedelta(hours=2)
        )
        await notifier.deliver_due(T0 + timedelta(hours=2))
        assert len(rx.requests) == 2
        resolved = rx.requests[1].json()
        assert resolved["state"] == "resolved"
        assert resolved["title"] == "Backup of app-example on node-example succeeded again"
        rows = await deliveries(session_factory)
        assert [(d.kind, d.status, d.channel_id) for d in rows] == [
            ("open", "sent", channel.id),
            ("resolved", "sent", channel.id),
        ]
        # The problem comes back: a new alert and a new message.
        third = await raise_(
            session_factory, EventId.BACKUP_FAILED, "stack:a", T0 + timedelta(hours=3)
        )
        assert third.id != first.id
        async with session_factory() as db:
            assert await db.scalar(select(func.count()).select_from(Alert)) == 2


async def test_parallel_raises_give_one_open_alert(session_factory: Factory) -> None:
    async def one(i: int) -> Alert:
        async with session_factory() as db:
            alert = await service.raise_alert(
                db, EventId.NODE_UNREACHABLE, "node:x", {"node": "n"}, now=T0 + timedelta(seconds=i)
            )
            await asyncio.sleep(0.01)
            await db.commit()
            return alert

    results = await asyncio.gather(*(one(i) for i in range(6)))
    assert len({a.id for a in results}) == 1
    async with session_factory() as db:
        alert = await db.scalar(select(Alert))
        assert alert is not None and alert.occurrences == 6


async def test_close_before_delivery_sends_nothing(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x", node="n")
        await close_(session_factory, EventId.NODE_UNREACHABLE, "node:x", T0)
        await notifier.deliver_due(T0 + timedelta(minutes=1))
        assert rx.requests == []
        assert [d.status for d in await deliveries(session_factory)] == ["cancelled"]


async def test_one_shot_summary(session_factory: Factory, notifier: Notifier) -> None:
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url), min_severity=Severity.INFO)
        async with session_factory.begin() as db:
            a = await alerts.round_summary(
                db,
                "nightly-example",
                succeeded=3,
                failed=1,
                skipped=0,
                duration_s=60,
                stacks=[
                    alerts.RoundStack("app-example", 42, 7, "succeeded"),
                    alerts.RoundStack("db-example", 30, 30, "incomplete"),
                    alerts.RoundStack("web-example", 0, 0, "cancelled"),
                    alerts.RoundStack("old-example", 5, 0, "unknown"),
                ],
            )
            b = await alerts.round_summary(
                db, "nightly-example", succeeded=4, failed=0, skipped=0, duration_s=50
            )
        assert a.id != b.id and a.status == b.status == AlertStatus.CLOSED.value
        await notifier.deliver_due(T0 + timedelta(days=1))
        titles = [r.json()["title"] for r in rx.requests]
        # Which stacks succeeded, failed and were skipped (specification, "riepilogo").
        assert (
            "Schedule nightly-example finished in 60 s. Succeeded (3): app-example (42 s / 7 s). "
            "Failed (1): db-example (30 s / 30 s), old-example (5 s / 0 s). "
            "Skipped (0): web-example (0 s / 0 s). Each stack: duration / downtime."
        ) in titles
        assert len(titles) == 2


async def test_round_skipped_lists_every_round(session_factory: Factory) -> None:
    async with session_factory.begin() as db:
        await alerts.round_skipped(db, "nightly-example", T0)
        alert = await alerts.round_skipped(db, "weekly-example", T0 + timedelta(hours=2))
    assert alert.params["rounds"] == [
        "nightly-example (2026-12-10T08:00:00+00:00)",
        "weekly-example (2026-12-10T10:00:00+00:00)",
    ]
    assert alert.occurrences == 2


async def test_channel_filters(session_factory: Factory) -> None:
    with fake_receiver() as rx:
        all_medium = await add_channel(session_factory, webhook(rx.url), name="all-medium")
        only_nodes = await add_channel(
            session_factory,
            webhook(rx.url),
            name="only-nodes",
            events=["node_unreachable"],
            min_severity=Severity.INFO,
        )
        critical = await add_channel(
            session_factory, webhook(rx.url), name="critical", min_severity=Severity.CRITICAL
        )
        await add_channel(
            session_factory, webhook(rx.url), name="off", enabled=False, min_severity=Severity.INFO
        )
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:1")
        await raise_(session_factory, EventId.AGENT_OUTDATED, "node:1")  # low
        await raise_(session_factory, EventId.STACK_NOT_RESTARTED, "stack:1")
        got = {(d.channel_id, d.alert_id) for d in await deliveries(session_factory)}
        async with session_factory() as db:
            ids = {a.event: a.id for a in await db.scalars(select(Alert))}
        assert got == {
            (all_medium.id, ids["node_unreachable"]),
            (all_medium.id, ids["stack_not_restarted"]),
            (only_nodes.id, ids["node_unreachable"]),
            (critical.id, ids["stack_not_restarted"]),
        }


# --- delivery ------------------------------------------------------------------------------


async def test_retries_with_growing_waits_then_failed(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as rx:
        channel = await add_channel(session_factory, webhook(rx.url))
        rx.reply(*(Reply(500) for _ in range(MAX_ATTEMPTS)))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        now = T0
        await notifier.deliver_due(now)
        for wait in RETRY_WAITS:
            (d,) = await deliveries(session_factory)
            assert d.status == "pending" and d.next_attempt_at == now + wait
            assert await notifier.deliver_due(now + wait - timedelta(seconds=1)) == 0
            now += wait
            await notifier.deliver_due(now)
        (d,) = await deliveries(session_factory)
        assert d.status == DeliveryStatus.FAILED.value
        assert d.attempts == MAX_ATTEMPTS == 4 and d.last_error == "http_500"
        assert len(rx.requests) == 4
        assert RETRY_WAITS[0] < RETRY_WAITS[1] < RETRY_WAITS[2]
        async with session_factory() as db:
            row = await db.get(AlertChannel, channel.id)
            assert row is not None and row.last_error == "http_500"


async def test_telegram_message_and_retry_after(
    session_factory: Factory, notifier: Notifier, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with fake_receiver(telegram_token=TOKEN) as rx:
        await add_channel(
            session_factory,
            TelegramConfig(token=TOKEN, chat_id="-1001234567890", api_url=rx.url),
            language="it",
        )
        async with session_factory.begin() as db:
            await settings_store.set_value(db, settings_store.TIMEZONE, "Europe/Rome")
            await settings_store.set_value(
                db, alert_settings.WEB_URL, "https://ferryway.example.test"
            )
            node = Node(name="node-example")
            db.add(node)
            await db.flush()
            alert = await alerts.node_unreachable(db, node, T0)
        rx.reply(
            Reply(429, b'{"ok": false, "error_code": 429, "parameters": {"retry_after": 120}}')
        )
        await notifier.deliver_due(T0)
        (d,) = await deliveries(session_factory)
        assert d.next_attempt_at == T0 + timedelta(seconds=120)  # longer than the first wait
        await notifier.deliver_due(T0 + timedelta(seconds=120))
        (d,) = await deliveries(session_factory)
        assert d.status == "sent"
        req = rx.requests[-1]
        assert req.path == f"/bot{TOKEN}/sendMessage"
        payload = req.json()
        assert payload["chat_id"] == "-1001234567890"
        assert "parse_mode" not in payload
        assert payload["link_preview_options"] == {"is_disabled": True}
        assert payload["text"] == (
            "Alta · Il nodo node-example non è raggiungibile dal 2026-12-10 09:00 CET\n"
            f"Dettagli: https://ferryway.example.test/alerts/{alert.id}"
        )
    assert not [r for r in caplog.records if TOKEN in r.getMessage()]


async def test_telegram_wrong_token_is_refused(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver(telegram_token=TOKEN) as rx:
        other = "987654321:test-only-other-token-BBBB"
        await add_channel(
            session_factory, TelegramConfig(token=other, chat_id="42", api_url=rx.url)
        )
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        await notifier.deliver_due(T0)
        (d,) = await deliveries(session_factory)
        assert d.last_error == "telegram_refused" and d.status == "pending"


async def test_webhook_signature_headers_and_escaping(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as rx:
        await add_channel(
            session_factory,
            webhook(
                rx.url,
                method="PUT",
                headers=[Header(name="Authorization", value=f"Bearer {HEADER_SECRET}")],
                hmac_secret=HMAC_SECRET,
                body_template='{"text": "{{message}}", "stack": "{{stack}}", "id": "{{alert_id}}"}',
            ),
        )
        alert = await raise_(
            session_factory,
            EventId.BACKUP_FAILED,
            "stack:q",
            stack='quote"and\\back\nline',
            node="n",
        )
        await notifier.deliver_due(T0)
        (req,) = rx.requests
        assert req.method == "PUT"
        assert req.headers["Authorization"] == f"Bearer {HEADER_SECRET}"
        assert req.headers["Content-Type"] == "application/json"
        assert json.loads(req.body)["stack"] == 'quote"and\\back\nline'
        assert json.loads(req.body)["id"] == str(alert.id)
        stamp = req.headers["X-Ferryway-Timestamp"]
        expected = hmac.new(HMAC_SECRET.encode(), stamp.encode() + b"." + req.body, hashlib.sha256)
        assert req.headers["X-Ferryway-Signature"] == f"sha256={expected.hexdigest()}"
        assert stamp == str(int(T0.timestamp()))


async def test_webhook_form_text_and_get(session_factory: Factory, notifier: Notifier) -> None:
    with fake_receiver() as rx:
        await add_channel(
            session_factory,
            webhook(rx.url, body_format="form", body_template="msg={{title}}&s={{severity}}"),
            name="form",
        )
        await add_channel(
            session_factory,
            webhook(
                rx.url,
                body_format="text",
                body_template="{{title}}",
                headers=[Header(name="Content-Type", value="text/x-custom")],
            ),
            name="text",
        )
        await add_channel(session_factory, webhook(rx.url, method="GET"), name="get")
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x", node="a&b c")
        await notifier.deliver_due(T0)
        by_type = {r.headers.get("Content-Type", r.method): r for r in rx.requests}
        form = by_type["application/x-www-form-urlencoded"]
        assert parse_qs(form.body.decode())["msg"] == [
            "Node a&b c unreachable since " + catalog.MISSING
        ]
        assert (
            by_type["text/x-custom"].body.decode()
            == "Node a&b c unreachable since " + catalog.MISSING
        )
        assert by_type["GET"].body == b""


async def test_redirect_and_unreachable(session_factory: Factory, notifier: Notifier) -> None:
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url), name="redirect")
        rx.reply(Reply(302, headers={"Location": rx.url + "/elsewhere"}))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        await notifier.deliver_due(T0)
        assert len(rx.requests) == 1
        (d,) = await deliveries(session_factory)
        assert d.last_error == "redirect"
        closed_url = rx.url
    async with session_factory.begin() as db:
        await db.delete(await db.get(AlertChannel, d.channel_id))
    await add_channel(session_factory, webhook(closed_url), name="gone")
    await raise_(session_factory, EventId.AGENT_OUTDATED, "node:y")  # low: not sent
    await raise_(session_factory, EventId.CERTIFICATE_NOT_RENEWED, "node:y")
    await notifier.deliver_due(T0)
    (d,) = await deliveries(session_factory)
    assert d.last_error == "unreachable"


async def test_disabled_channel_drops_waiting_messages(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as rx:
        channel = await add_channel(session_factory, webhook(rx.url))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        async with session_factory.begin() as db:
            row = await db.get(AlertChannel, channel.id)
            assert row is not None
            row.enabled = False
        await notifier.deliver_due(T0)
        assert rx.requests == []
        assert [d.status for d in await deliveries(session_factory)] == ["cancelled"]


async def test_send_test(session_factory: Factory, notifier: Notifier) -> None:
    with fake_receiver() as rx:
        channel = await add_channel(session_factory, webhook(rx.url), name="test-me")
        result = await notifier.send_test(channel.id, T0)
        assert result.ok
        assert rx.requests[0].json()["state"] == "test"
        assert rx.requests[0].json()["title"] == "Test message from Ferryway: channel test-me works"
        rx.reply(Reply(503))
        result = await notifier.send_test(channel.id, T0)
        assert not result.ok and result.error == "http_503"


# --- checks --------------------------------------------------------------------------------


async def test_unknown_operation_after_one_hour(
    session_factory: Factory, notifier: Notifier
) -> None:
    async with session_factory.begin() as db:
        node = Node(name="node-example")
        db.add(node)
        await db.flush()
        stack = Stack(
            node_id=node.id,
            key="compose:app",
            kind="compose",
            name="app-example",
            status="present",
            first_seen_at=T0,
            last_seen_at=T0,
            has_database_detected=False,
            max_downtime_minutes=30,
            health_timeout_minutes=5,
        )
        db.add(stack)
        await db.flush()
        # As stage 6 leaves a backup: unknown since T0, no finish time while unknown.
        backup = Operation(
            type="backup",
            node_id=node.id,
            stack_id=stack.id,
            status=OperationStatus.UNKNOWN.value,
            requested_by="system",
            deadline_at=T0,
            unknown_since=T0,
            finished_at=None,
        )
        read = Operation(
            type="inventory",
            node_id=node.id,
            status=OperationStatus.UNKNOWN.value,
            requested_by="system",
            deadline_at=T0,
            finished_at=T0,
        )
        db.add_all([backup, read])
    await notifier.check_unknown_operations(T0 + timedelta(minutes=59))
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(Alert)) == 0
    await notifier.check_unknown_operations(T0 + timedelta(hours=1))
    await notifier.check_unknown_operations(T0 + timedelta(hours=2))
    async with session_factory() as db:
        (alert,) = list(await db.scalars(select(Alert)))
        assert alert.event == "operation_unknown" and alert.operation_id == backup.id
        assert alert.params["stack"] == "app-example" and alert.params["operation"] == "backup"
        assert alert.params["since"] == T0.isoformat()
        op = await db.get(Operation, backup.id)
        assert op is not None
        op.status = OperationStatus.SUCCEEDED.value
        await db.commit()
    await notifier.check_unknown_operations(T0 + timedelta(hours=3))
    async with session_factory() as db:
        alert = await db.get(Alert, alert.id, populate_existing=True)
        assert alert is not None and alert.status == "closed" and alert.closed_by == "system"


async def test_purge_closed_alerts(session_factory: Factory, notifier: Notifier) -> None:
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        old = await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:old")
        await notifier.deliver_due(T0)
        await close_(session_factory, EventId.NODE_UNREACHABLE, "node:old", T0)
        kept = await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:open")
    async with session_factory.begin() as db:
        user = User(username="observer-example", role=Role.OBSERVER)
        db.add(user)
        await db.flush()
        db.add_all([AlertRead(alert_id=a.id, user_id=user.id) for a in (old, kept)])
    async with session_factory() as db:
        # The closed alert has its opening and its "resolved" delivery and a read mark.
        rows = await db.scalars(select(AlertDelivery.kind).where(AlertDelivery.alert_id == old.id))
        assert sorted(rows) == ["open", "resolved"]
    assert await notifier.purge(T0 + timedelta(days=89)) == 0
    assert await notifier.purge(T0 + timedelta(days=91)) == 1
    async with session_factory() as db:
        assert [a.key for a in await db.scalars(select(Alert))] == ["node:open"]
        # Deliveries and read marks went with it (database cascade).
        assert {d.alert_id for d in await db.scalars(select(AlertDelivery))} == {kept.id}
        assert [r.alert_id for r in await db.scalars(select(AlertRead))] == [kept.id]
        entry = await db.scalar(select(AuditEntry).where(AuditEntry.action == "alerts.purge"))
        assert entry is not None and entry.actor == audit.SYSTEM


async def test_close_while_the_opening_message_is_sent(
    session_factory: Factory, notifier: Notifier
) -> None:
    """The alert closes while the worker sends its opening message: the message is recorded
    as sent and the "resolved" message follows."""

    class ClosingSender(Sender):
        async def send(self, cfg: channels.Config, message: Message) -> Result:
            if message.state == "open":
                assert await close_(session_factory, EventId.NODE_UNREACHABLE, "node:x", T0)
            return await super().send(cfg, message)

    notifier.sender = ClosingSender()
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x", node="n")
        await notifier.deliver_due(T0)
        assert [(d.kind, d.status) for d in await deliveries(session_factory)] == [
            ("open", "sent"),
            ("resolved", "pending"),
        ]
        await notifier.deliver_due(T0)
        assert [r.json()["state"] for r in rx.requests] == ["open", "resolved"]
        assert [d.status for d in await deliveries(session_factory)] == ["sent", "sent"]


async def test_one_shot_cancelled_while_sent_gets_no_resolved(
    session_factory: Factory, notifier: Notifier
) -> None:
    channel_id: list[Any] = []

    class DisablingSender(Sender):
        async def send(self, cfg: channels.Config, message: Message) -> Result:
            async with session_factory.begin() as db:
                await service.cancel_pending(db, channel_id[0])
            return await super().send(cfg, message)

    notifier.sender = DisablingSender()
    with fake_receiver() as rx:
        channel = await add_channel(session_factory, webhook(rx.url), min_severity=Severity.INFO)
        channel_id.append(channel.id)
        async with session_factory.begin() as db:
            await alerts.round_summary(
                db, "nightly-example", succeeded=1, failed=0, skipped=0, duration_s=1
            )
        await notifier.deliver_due(T0)
        assert len(rx.requests) == 1
        assert [(d.kind, d.status) for d in await deliveries(session_factory)] == [("open", "sent")]


async def test_a_message_that_cannot_be_prepared_ends_failed(
    session_factory: Factory, notifier: Notifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Message:
        raise KeyError("title")

    monkeypatch.setattr(service, "build_message", broken)
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        now = T0
        await notifier.deliver_due(now)
        (d,) = await deliveries(session_factory)
        assert (d.status, d.attempts, d.last_error) == ("pending", 1, "other")
        assert d.next_attempt_at == now + RETRY_WAITS[0]
        for wait in RETRY_WAITS:
            now += wait
            await notifier.deliver_due(now)
        (d,) = await deliveries(session_factory)
        assert (d.status, d.attempts) == ("failed", MAX_ATTEMPTS)
        assert rx.requests == []


async def test_a_dead_channel_does_not_hold_up_the_others(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as gone:
        dead_url = gone.url
    await add_channel(session_factory, webhook(dead_url), name="dead")
    await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:a")
    await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:b", T0 + timedelta(seconds=1))
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url), name="alive")
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:c", T0 + timedelta(seconds=2))
        assert await notifier.deliver_due(T0 + timedelta(seconds=3)) == 2
        assert len(rx.requests) == 1
    rows = await deliveries(session_factory)
    # The dead channel: one attempt, its two other messages wait; the live one was sent.
    assert sorted((d.attempts, d.status) for d in rows) == [
        (0, "pending"),
        (0, "pending"),
        (1, "pending"),
        (1, "sent"),
    ]


async def test_hooks_with_details(session_factory: Factory) -> None:
    async with session_factory.begin() as db:
        node = Node(name="node-example")
        db.add(node)
        await db.flush()
        stack = Stack(
            node_id=node.id,
            key="compose:app",
            kind="compose",
            name="app-example",
            has_database_detected=False,
            max_downtime_minutes=30,
            health_timeout_minutes=5,
        )
        db.add(stack)
        await db.flush()
        down = await alerts.stack_not_restarted(
            db, stack, node.name, None, container="app-example-db-1", container_state="exited (1)"
        )
        repo = node.id
        first = await alerts.unknown_copy(db, repo, stack, "dest-example", "a1b2c3d4")
        second = await alerts.unknown_copy(db, repo, stack, "dest-example", "e5f6a7b8")
        again = await alerts.unknown_copy(db, repo, stack, "dest-example", "e5f6a7b8")
    assert down.params["container"] == "app-example-db-1"
    assert down.params["container_state"] == "exited (1)"
    values = service.display_values(down.params, service.ZoneInfo("UTC"))
    title = catalog.event_title("en", EventId.STACK_NOT_RESTARTED, values, resolved=False)
    assert title.endswith("(container app-example-db-1: exited (1))")
    # One alert per unknown snapshot; the same snapshot again only counts.
    assert first.id != second.id and again.id == second.id and second.occurrences == 2


async def test_parallel_skipped_rounds_are_all_listed(session_factory: Factory) -> None:
    """Two rounds found skipped at the same time, with no alert open yet: both are listed
    (the list is appended under the alert's row lock; PostgreSQL runs them in parallel)."""

    async def one(name: str) -> None:
        async with session_factory() as db:
            await alerts.round_skipped(db, name, T0)
            await asyncio.sleep(0.05)
            await db.commit()

    await asyncio.gather(*(one(f"round-{i}-example") for i in range(4)))
    async with session_factory() as db:
        (alert,) = list(await db.scalars(select(Alert)))
    assert sorted(alert.params["rounds"]) == [
        f"round-{i}-example (2026-12-10T08:00:00+00:00)" for i in range(4)
    ]
    assert alert.occurrences == 4


async def test_parallel_read_marks_do_not_fail(session_factory: Factory) -> None:
    from ferryway_central.api.alerts import _mark_read

    alert = await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
    async with session_factory.begin() as db:
        user = User(username="reader-example", role=Role.OBSERVER.value)
        db.add(user)

    async def one() -> None:
        async with session_factory() as db:
            await _mark_read(db, user, [alert.id])
            await asyncio.sleep(0.05)
            await db.commit()

    await asyncio.gather(one(), one(), one())
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(AlertRead)) == 1


async def test_an_acknowledged_unknown_copy_is_not_raised_again(session_factory: Factory) -> None:
    async with session_factory.begin() as db:
        node = Node(name="node-example")
        db.add(node)
        await db.flush()
        stack = Stack(
            node_id=node.id,
            key="compose:app",
            kind="compose",
            name="app-example",
            has_database_detected=False,
            max_downtime_minutes=30,
            health_timeout_minutes=5,
        )
        db.add(stack)
        await db.flush()
        first = await alerts.unknown_copy(db, node.id, stack, "dest-example", "a" * 64)
        await service.close(db, first, by=str(uuid.uuid4()))  # an administrator closed it
        # The next scan (also after a restart) finds the same snapshot: nothing new.
        again = await alerts.unknown_copy(db, node.id, stack, "dest-example", "a" * 64)
        other = await alerts.unknown_copy(db, node.id, stack, "dest-example", "b" * 64)
    assert again.id == first.id and again.status == AlertStatus.CLOSED.value
    assert other.id != first.id and other.status == AlertStatus.OPEN.value
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(Alert)) == 2


async def test_closing_messages_say_why(session_factory: Factory, notifier: Notifier) -> None:
    """ "Resolved" only when the condition ended; a removed subject and a manual close say so."""
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        for key in ("node:a", "node:b", "node:c"):
            await raise_(session_factory, EventId.NODE_UNREACHABLE, key, node=key[5:])
        await notifier.deliver_due(T0)
        async with session_factory.begin() as db:
            await service.close_alert(db, EventId.NODE_UNREACHABLE, "node:a", now=T0)
            await service.close_alert(db, EventId.NODE_UNREACHABLE, "node:b", now=T0, gone=True)
            alert = await service.find_open(db, EventId.NODE_UNREACHABLE, "node:c", lock=True)
            assert alert is not None
            await service.close(db, alert, by=str(uuid.uuid4()), now=T0)
        await notifier.deliver_due(T0 + timedelta(seconds=1))
        closing = {r.json()["title"]: r.json()["state"] for r in rx.requests[3:]}
        messages = [r.json()["message"] for r in rx.requests[3:]]
    assert closing == {
        "Node a is reachable again": "resolved",
        "Node b unreachable since \u2013": "closed",
        "Node c unreachable since \u2013": "closed",
    }
    assert sorted(m.split(" · ")[0] for m in messages) == [
        "Closed by an administrator",
        "No longer monitored",
        "Resolved",
    ]


async def test_message_says_what_happened_and_links_the_operation(
    session_factory: Factory,
) -> None:
    op_id = uuid.uuid4()
    async with session_factory.begin() as db:
        alert = await service.raise_alert(
            db,
            EventId.BACKUP_FAILED,
            "stack:x",
            {"stack": "app-example", "node": "node-example", "reason": "downtime_limit"},
            now=T0,
        )
        odd = await service.raise_alert(
            db, EventId.CATALOG_COPY_FAILED, "catalog:x", {"reason": "brand_new_code"}, now=T0
        )
    alert.operation_id = op_id  # set outside the session: no operation row needed for the text
    zone = service.ZoneInfo("UTC")
    url = "https://ferryway.example.test"
    msg = service.build_message(alert, language="en", resolved=False, web_url=url, zone=zone)
    assert msg.text.split("\n") == [
        "High · Backup of app-example on node-example failed",
        "The copy reached the downtime limit and was stopped. The stack was started again. "
        "Raise the limit for this stack if the copy needs more time.",
        f"Operation: {url}/activity/{op_id}",
        f"Details: {url}/alerts/{alert.id}",
    ]
    it = service.build_message(odd, language="it", resolved=False, web_url=None, zone=zone)
    assert it.text.split("\n")[1] == "Codice dell'errore: brand_new_code"
    # The resolved message does not repeat the failure.
    alert.status, alert.closed_by, alert.closed_at = "closed", service.SYSTEM, T0
    done = service.build_message(alert, language="en", resolved=True, web_url=None, zone=zone)
    assert done.text == "Resolved · Backup of app-example on node-example succeeded again"
    assert done.state == "resolved"


@pytest.mark.parametrize(
    ("body", "headers", "expected"),
    [
        (b'{"parameters": {"retry_after": 1e999}}', {}, None),
        (b'{"parameters": {"retry_after": "nan"}}', {}, None),
        (b'{"parameters": {"retry_after": 1e20}}', {}, 3600.0),
        (b'{"parameters": {"retry_after": -5}}', {}, None),
        (b'{"parameters": {"retry_after": true}}', {}, None),
        (b'{"ok": false}', {"Retry-After": "90"}, 90.0),  # no parameters: the header counts
        (b"[" * 5000, {"Retry-After": "12"}, 12.0),  # not usable JSON
        (b"", {"Retry-After": "nan"}, None),
        (b"", {"Retry-After": "inf"}, None),
        (b"", {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
    ],
)
def test_retry_after_only_finite_positive_values(
    body: bytes, headers: dict[str, str], expected: float | None
) -> None:
    assert senders._retry_after(body, httpx.Headers(headers)) == expected


@pytest.mark.parametrize("value", ["nan", "1e20", "inf"])
async def test_a_bad_retry_after_still_ends_failed(
    session_factory: Factory, notifier: Notifier, value: str
) -> None:
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        rx.reply(*(Reply(429, headers={"Retry-After": value}) for _ in range(MAX_ATTEMPTS)))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        now = T0
        for _ in range(MAX_ATTEMPTS):
            await notifier.deliver_due(now)
            now += timedelta(hours=2)
        (d,) = await deliveries(session_factory)
        assert (d.status, d.attempts, d.last_error) == ("failed", MAX_ATTEMPTS, "http_429")


async def test_retry_after_from_a_webhook_is_capped(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url))
        rx.reply(Reply(429, headers={"Retry-After": "1e20"}))
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x")
        await notifier.deliver_due(T0)
        (d,) = await deliveries(session_factory)
        assert d.next_attempt_at == T0 + timedelta(hours=1)


@contextlib.contextmanager
def dribbling_server(headers_first: bool) -> Iterator[str]:
    """A receiver that answers one byte at a time (or not at all before the headers)."""
    stop = threading.Event()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    sock.settimeout(0.1)

    def serve() -> None:
        conns = []
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            conns.append(conn)
            conn.recv(65536)
            if headers_first:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
                for _ in range(100):
                    if stop.wait(0.1):
                        break
                    with contextlib.suppress(OSError):
                        conn.sendall(b"x")
        for conn in conns:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        stop.set()
        thread.join()
        sock.close()


async def test_a_slow_receiver_is_cut_at_the_deadline() -> None:
    sender = Sender(timeout=1.0, deadline=0.6)
    msg = Message(event="test", severity="info", state="test", title="t", text="t")
    with dribbling_server(headers_first=True) as url:
        start = asyncio.get_running_loop().time()
        result = await sender.send(WebhookConfig(url=url + "/hook"), msg)
        took = asyncio.get_running_loop().time() - start
    assert (result.ok, result.error) == (False, "timeout")
    assert took < 3
    with dribbling_server(headers_first=False) as url:
        start = asyncio.get_running_loop().time()
        assert await ping._once(url + "/ping", None, deadline=0.3) == "timeout"
        assert asyncio.get_running_loop().time() - start < 3


async def test_a_burst_for_a_dead_channel_does_not_hold_up_the_others(
    session_factory: Factory, notifier: Notifier
) -> None:
    with fake_receiver() as gone:
        dead_url = gone.url
    await add_channel(session_factory, webhook(dead_url), name="dead")
    for i in range(25):
        await raise_(
            session_factory, EventId.NODE_UNREACHABLE, f"node:{i}", T0 + timedelta(seconds=i)
        )
    with fake_receiver() as rx:
        await add_channel(session_factory, webhook(rx.url), name="alive")
        await raise_(session_factory, EventId.NODE_UNREACHABLE, "node:x", T0 + timedelta(minutes=1))
        # The dead channel's 25 older messages come first; the live one is sent in this run.
        assert await notifier.deliver_due(T0 + timedelta(minutes=2)) == 2
        assert len(rx.requests) == 1


# --- heartbeat ping ------------------------------------------------------------------------


async def test_round_ping() -> None:
    sleeps: list[float] = []

    async def no_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    with fake_receiver() as rx:
        ok = rx.url + "/api/push/test-only-push?status=up"
        fail = rx.url + "/api/push/test-only-push?status=down"
        result = await ping.round_ping(ok, fail, succeeded=True, sleep=no_sleep)
        assert result.called and result.ok and result.attempts == 1
        result = await ping.round_ping(ok, fail, succeeded=False, sleep=no_sleep)
        assert result.ok
        assert [r.path for r in rx.requests] == [
            "/api/push/test-only-push?status=up",
            "/api/push/test-only-push?status=down",
        ]
        assert all(r.method == "GET" for r in rx.requests)
        assert not (await ping.round_ping(ok, None, succeeded=False)).called
        rx.reply(Reply(500), Reply(502), Reply(200))
        result = await ping.ping(ok, sleep=no_sleep)
        assert result.ok and result.attempts == 3 and sleeps == [10, 30]
        rx.reply(*(Reply(500) for _ in range(4)))
        result = await ping.ping(ok, sleep=no_sleep)
        assert not result.ok and result.attempts == 4 and result.error == "http_500"
        assert sleeps[2:] == [10, 30, 90]
        rx.reply(Reply(301, headers={"Location": "/x"}))
        assert (await ping.ping(ok, waits=())).error == "redirect"
    with pytest.raises(ping.PingUrlError):
        ping.validate_ping_url("ftp://monitor.example.test/x")

    class Broken(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise ValueError(f"cannot call {request.url}")

    result = await ping.ping(
        "https://monitor.example.test/api/push/test-only-push", waits=(), transport=Broken()
    )
    assert (result.ok, result.error) == (False, "other")


@pytest.mark.parametrize("delay", [0.0, 0.001, 0.004])
async def test_worker_stops_between_runs(session_factory: Factory, delay: float) -> None:
    # Cancelling the loop inside a database session would leave the connection to the garbage
    # collector (an "unclosed database" warning on SQLite): stop_task lets the run finish.
    for _ in range(20):
        worker = Notifier(session_factory, lambda: KEYS)
        task = asyncio.create_task(worker.run(every=timedelta(0)))
        await asyncio.sleep(delay)
        await loops.stop_task(worker.stop, task)
        assert task.done() and not task.cancelled()
    gc.collect()
