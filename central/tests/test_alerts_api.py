"""Alerts through the API and the hooks wired in the running central: channels (admin only,
write-only secrets, validation, test message), alert list, read state, summary, closing,
settings, the health endpoint, the failed sign-in and node monitor hooks, and a leak check of
every channel secret in responses, logs, audit entries and alert rows."""

import logging
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central import alerts
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Certificate, Node
from ferryway_central.db.models_alerts import Alert, AlertChannel, AlertDelivery
from ferryway_central.migration.service import OpenMigrationCopies
from ferryway_central.notify import channels, ping
from ferryway_central.notify.events import EventId
from ferryway_central.notify.maintenance_hooks import AlertMaintenanceHooks
from ferryway_central.notify.migration_hooks import AlertMigrationHooks
from ferryway_central.notify.restore_hooks import AlertRestoreHooks
from ferryway_central.notify.schedule_hooks import AlertScheduleHooks
from ferryway_central.restores.service import OpenRestoreCopies
from ferryway_central.restoretest.service import OpenTestCopies
from ferryway_central.schedule import hooks as schedule_hooks
from tests.fake_receiver import FakeReceiver, fake_receiver
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    session_of,
    step_up,
)

TOKEN = "123456789:test-only-telegram-token-CCCC"  # noqa: S105 - fake test value
HEADER_SECRET = "test-only-header-secret-4242"  # noqa: S105 - fake test value
HMAC_SECRET = "test-only-hmac-secret-abcdefgh"  # noqa: S105 - fake test value
URL_SECRET = "test-only-url-query-secret"  # noqa: S105 - fake test value
OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value
SECRETS = (TOKEN, HEADER_SECRET, HMAC_SECRET, URL_SECRET)


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, Admin]]:
    caplog.set_level(logging.DEBUG)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield client, admin


@pytest.fixture
def rx() -> Iterator[FakeReceiver]:
    with fake_receiver(telegram_token=TOKEN) as receiver:
        yield receiver


def call(client: TestClient, fn: Any, *args: Any) -> Any:
    """Run ``fn(db, *args)`` in a committed transaction on the app's event loop."""
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    assert client.portal is not None

    async def run() -> Any:
        async with runtime.session_factory() as db:
            result = await fn(db, *args)
            await db.commit()
            return result

    return client.portal.call(run)


async def _stop(monitor: Any) -> None:
    monitor.stop.set()


def deliver(client: TestClient, c: Clock) -> None:
    notifier = client.app.state.notifier  # type: ignore[attr-defined]
    assert client.portal is not None
    client.portal.call(notifier.deliver_due, c.now)


def observer(client: TestClient, c: Clock, admin: Admin) -> tuple[TestClient, Any]:
    r = client.post(
        "/api/v1/users",
        json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201, r.text
    cm = other_client(client, headers=dict(CSRF))
    obs = cm.__enter__()
    enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
    return obs, cm


def telegram_body(rx: FakeReceiver, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "telegram",
        "name": "telegram-example",
        "language": "en",
        "telegram": {"token": TOKEN, "chat_id": "-100123", "api_url": rx.url},
        **extra,
    }


def webhook_body(rx: FakeReceiver, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "webhook",
        "name": "gateway-example",
        "min_severity": "high",
        "webhook": {
            "url": f"{rx.url}/send?apikey={URL_SECRET}",
            "headers": [{"name": "X-Api-Key", "value": HEADER_SECRET}],
            "hmac_secret": HMAC_SECRET,
            **extra,
        },
    }


# --- channels --------------------------------------------------------------------------------


def test_channels_crud_and_write_only_secrets(
    env: tuple[TestClient, Admin], c: Clock, rx: FakeReceiver
) -> None:
    client, _admin = env
    r = client.post("/api/v1/alerts/channels", json=telegram_body(rx))
    assert r.status_code == 201, r.text
    tg = r.json()
    assert tg["summary"] == {"chat_id": "-100123", "api_url": rx.url, "token_set": True}
    assert tg["events"] is None and tg["min_severity"] == "medium"
    r = client.post("/api/v1/alerts/channels", json=webhook_body(rx))
    assert r.status_code == 201, r.text
    wh = r.json()
    assert wh["summary"]["url_hint"] == rx.url
    assert wh["summary"]["headers"] == ["X-Api-Key"] and wh["summary"]["hmac_set"] is True
    assert wh["summary"]["body_template"] == channels.DEFAULT_TEMPLATE
    listed = client.get("/api/v1/alerts/channels")
    assert [ch["name"] for ch in listed.json()] == ["gateway-example", "telegram-example"]
    for text in (r.text, listed.text):
        assert not any(secret in text for secret in SECRETS)

    # Update without secrets keeps them: the header keeps its value, the URL its query.
    r = client.patch(
        f"/api/v1/alerts/channels/{wh['id']}",
        json={
            "events": ["node_unreachable", "backup_failed"],
            "webhook": {"headers": [{"name": "X-Api-Key"}], "body_template": '{"t": "{{title}}"}'},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["events"] == ["node_unreachable", "backup_failed"]
    r = client.post(f"/api/v1/alerts/channels/{wh['id']}/test")
    assert r.json() == {"ok": True, "error": None}
    req = rx.requests[-1]
    assert req.path == f"/send?apikey={URL_SECRET}"
    assert req.headers["X-Api-Key"] == HEADER_SECRET
    assert "X-Ferryway-Signature" in req.headers
    # No language given: the installation's (Italian in the test setup).
    assert wh["language"] == "it"
    assert req.json() == {"t": "Messaggio di prova da Ferryway: il canale gateway-example funziona"}
    # Removing the signing secret.
    r = client.patch(
        f"/api/v1/alerts/channels/{wh['id']}",
        json={"webhook": {"hmac_remove": True, "headers": [{"name": "X-Api-Key"}]}},
    )
    assert r.json()["summary"]["hmac_set"] is False
    # Telegram test through the fake Bot API server.
    r = client.post(f"/api/v1/alerts/channels/{tg['id']}/test")
    assert r.json() == {"ok": True, "error": None}
    assert rx.requests[-1].path == f"/bot{TOKEN}/sendMessage"
    # Switch off, rename, delete (audited with name and kind only).
    r = client.patch(
        f"/api/v1/alerts/channels/{tg['id']}", json={"enabled": False, "name": "tg-off"}
    )
    assert r.json()["enabled"] is False and r.json()["name"] == "tg-off"
    assert client.delete(f"/api/v1/alerts/channels/{tg['id']}").status_code == 204
    with session_of(client) as db:
        actions = [
            e.action
            for e in db(select(AuditEntry).where(AuditEntry.action.like("alert_channel.%")))
        ]
        assert actions.count("alert_channel.create") == 2
        assert "alert_channel.test" in actions and "alert_channel.delete" in actions
        stored = db(select(AlertChannel))
        assert [row.name for row in stored] == ["gateway-example"]
        assert HEADER_SECRET.encode() not in stored[0].config


def test_channel_validation(env: tuple[TestClient, Admin], rx: FakeReceiver) -> None:
    client, _admin = env
    cases = [
        (webhook_body(rx, body_template='{"x": "{{secret_value}}"}'), 422, "placeholder_unknown"),
        (webhook_body(rx, body_template='{"x": {{title}}}'), 422, "body_invalid"),
        (webhook_body(rx, url="ftp://hook.example.test/x"), 422, "channel_invalid"),
        (webhook_body(rx, headers=[{"name": "Host", "value": "x"}]), 422, "channel_invalid"),
        (webhook_body(rx, headers=[{"name": "X-A", "value": "a\r\nb"}]), 422, "channel_invalid"),
        (webhook_body(rx, hmac_secret="short"), 422, "channel_invalid"),  # noqa: S106
        ({**telegram_body(rx), "telegram": {"chat_id": "1"}}, 422, "secret_missing"),
        (
            {**telegram_body(rx), "telegram": {"token": "nope", "chat_id": "1"}},
            422,
            "channel_invalid",
        ),
        ({**telegram_body(rx), "language": "xx"}, 422, "channel_invalid"),
        ({**telegram_body(rx), "webhook": {"url": rx.url}}, 422, "channel_invalid"),
    ]
    for body, status, code in cases:
        r = client.post("/api/v1/alerts/channels", json=body)
        assert (r.status_code, r.json().get("code")) == (status, code), body
        assert not any(secret in r.text for secret in SECRETS)
    assert client.post("/api/v1/alerts/channels", json=telegram_body(rx)).status_code == 201
    r = client.post("/api/v1/alerts/channels", json=telegram_body(rx))
    assert (r.status_code, r.json()["code"]) == (409, "channel_name_taken")
    # A GET webhook has no body: any template is accepted.
    body = webhook_body(rx, method="GET", body_template="{{whatever}}")
    body["name"] = "get-example"
    assert client.post("/api/v1/alerts/channels", json=body).status_code == 201


def test_stored_secrets_stay_with_their_destination(
    env: tuple[TestClient, Admin], rx: FakeReceiver
) -> None:
    client, _admin = env
    tg = client.post("/api/v1/alerts/channels", json=telegram_body(rx)).json()
    wh = client.post(
        "/api/v1/alerts/channels",
        json=webhook_body(rx, method="PUT", body_format="text", body_template="{{title}}"),
    ).json()
    with fake_receiver(telegram_token=TOKEN) as other:
        # Telegram: another server needs the token again; leaving api_url out keeps the server.
        r = client.patch(
            f"/api/v1/alerts/channels/{tg['id']}",
            json={"telegram": {"chat_id": "-100123", "api_url": other.url}},
        )
        assert (r.status_code, r.json()["code"]) == (422, "secrets_required")
        r = client.patch(
            f"/api/v1/alerts/channels/{tg['id']}", json={"telegram": {"chat_id": "-200"}}
        )
        assert r.json()["summary"]["api_url"] == rx.url
        # Webhook: another host needs the header values and the signing secret again.
        moved = f"{other.url}/hook"
        for webhook in (
            {"url": moved},
            {"url": moved, "headers": [{"name": "X-Api-Key"}], "hmac_remove": True},
            {"url": moved, "headers": [{"name": "X-Api-Key", "value": "test-only-new-value"}]},
        ):
            r = client.patch(f"/api/v1/alerts/channels/{wh['id']}", json={"webhook": webhook})
            assert (r.status_code, r.json()["code"]) == (422, "secrets_required"), webhook
        for channel in (tg, wh):
            assert client.post(f"/api/v1/alerts/channels/{channel['id']}/test").json()["ok"]
        assert other.requests == []
        r = client.patch(
            f"/api/v1/alerts/channels/{wh['id']}",
            json={
                "webhook": {
                    "url": moved,
                    "headers": [{"name": "X-Api-Key", "value": "test-only-new-value"}],
                    "hmac_remove": True,
                }
            },
        )
        assert r.status_code == 200, r.text
        # Omitted webhook fields keep their stored values.
        assert r.json()["summary"]["method"] == "PUT"
        assert r.json()["summary"]["body_format"] == "text"
        assert r.json()["summary"]["body_template"] == "{{title}}"
        assert client.post(f"/api/v1/alerts/channels/{wh['id']}/test").json()["ok"]
        (req,) = other.requests
        assert req.method == "PUT" and req.headers["X-Api-Key"] == "test-only-new-value"
        # The same URL (a trailing slash aside) keeps the stored values.
        r = client.patch(
            f"/api/v1/alerts/channels/{wh['id']}", json={"webhook": {"url": f"{moved}/"}}
        )
        assert r.status_code == 200, r.text
        # Same host, other path or query: another address (owner decision of 11 Dec), the
        # stored header value must be entered again.
        for url in (f"{other.url}/b", f"{moved}?tenant=b"):
            r = client.patch(f"/api/v1/alerts/channels/{wh['id']}", json={"webhook": {"url": url}})
            assert (r.status_code, r.json()["code"]) == (422, "secrets_required"), url
        r = client.patch(
            f"/api/v1/alerts/channels/{wh['id']}",
            json={
                "webhook": {
                    "url": f"{other.url}/b",
                    "headers": [{"name": "X-Api-Key", "value": "test-only-new-value"}],
                }
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["summary"]["headers"] == ["X-Api-Key"]
        # Telegram: another path on the same server is another address too.
        r = client.patch(
            f"/api/v1/alerts/channels/{tg['id']}",
            json={"telegram": {"chat_id": "-200", "api_url": f"{rx.url}/other"}},
        )
        assert (r.status_code, r.json()["code"]) == (422, "secrets_required")
        r = client.patch(
            f"/api/v1/alerts/channels/{tg['id']}",
            json={"telegram": {"chat_id": "-200", "api_url": f"{rx.url}/"}},
        )
        assert r.status_code == 200, r.text
        # The public Bot API server is chosen with an explicit null.
        r = client.patch(
            f"/api/v1/alerts/channels/{tg['id']}",
            json={"telegram": {"chat_id": "-200", "api_url": None, "token": TOKEN}},
        )
        assert r.json()["summary"]["api_url"] == channels.TELEGRAM_API


def test_observer_sees_alerts_not_channels(
    env: tuple[TestClient, Admin], c: Clock, rx: FakeReceiver
) -> None:
    client, admin = env
    channel = client.post("/api/v1/alerts/channels", json=telegram_body(rx)).json()
    alert = call(
        client, lambda db: alerts.raise_alert(db, EventId.NODE_UNREACHABLE, "node:x", {"node": "n"})
    )
    obs, cm = observer(client, c, admin)
    try:
        assert obs.get("/api/v1/alerts").status_code == 200
        assert obs.get("/api/v1/alerts/settings").status_code == 200
        assert obs.post(f"/api/v1/alerts/{alert.id}/read").status_code == 200
        for method, url in [
            ("GET", "/api/v1/alerts/channels"),
            ("POST", "/api/v1/alerts/channels"),
            ("PATCH", f"/api/v1/alerts/channels/{channel['id']}"),
            ("DELETE", f"/api/v1/alerts/channels/{channel['id']}"),
            ("POST", f"/api/v1/alerts/channels/{channel['id']}/test"),
            ("POST", f"/api/v1/alerts/{alert.id}/close"),
            ("PATCH", "/api/v1/alerts/settings"),
        ]:
            assert obs.request(method, url, json={}).status_code == 403, url
        # Read state is per user.
        assert obs.get("/api/v1/alerts/summary").json()["unread"] == 0
        assert client.get("/api/v1/alerts/summary").json()["unread"] == 1
    finally:
        cm.__exit__(None, None, None)


# --- alerts ------------------------------------------------------------------------------------


def test_list_read_close_and_deliveries(
    env: tuple[TestClient, Admin], c: Clock, rx: FakeReceiver
) -> None:
    client, _admin = env
    # The node monitor (every 15 s) closes an unreachable alert whose node does not exist
    # ("node:1" here): stopped, so that a slow run cannot close it before the test does.
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    assert client.portal is not None
    client.portal.call(_stop, monitor)
    client.post("/api/v1/alerts/channels", json=telegram_body(rx))
    a1 = call(
        client,
        lambda db: alerts.raise_alert(
            db,
            EventId.NODE_UNREACHABLE,
            "node:1",
            {"node": "node-example", "since": c.now.isoformat()},
        ),
    )
    c.advance(seconds=1)
    a2 = call(
        client,
        lambda db: alerts.raise_alert(
            db,
            EventId.UNKNOWN_COPY,
            "repository:1",
            {"stack": "app-example", "destination": "nas-example"},
        ),
    )
    c.advance(seconds=1)
    a3 = call(
        client,
        lambda db: alerts.round_summary(
            db, "nightly-example", succeeded=1, failed=0, skipped=0, duration_s=5
        ),
    )
    summary = client.get("/api/v1/alerts/summary").json()
    assert summary == {"unread": 3, "open": 2, "open_by_severity": {"high": 2}}
    page = client.get("/api/v1/alerts", params={"state": "open"}).json()
    assert [i["id"] for i in page["items"]] == [str(a2.id), str(a1.id)]
    assert page["items"][0]["unread"] is True and page["has_more"] is False
    closed = client.get("/api/v1/alerts", params={"state": "closed"}).json()["items"]
    assert [i["id"] for i in closed] == [str(a3.id)] and closed[0]["kind"] == "one_shot"
    first = client.get("/api/v1/alerts", params={"limit": 1}).json()
    assert first["has_more"] is True
    older = client.get(
        "/api/v1/alerts", params={"limit": 1, "before": first["items"][0]["id"]}
    ).json()
    assert [i["id"] for i in older["items"]] == [str(a1.id)]

    deliver(client, c)
    detail = client.get(f"/api/v1/alerts/{a1.id}").json()
    assert [(d["channel_name"], d["status"], d["kind"]) for d in detail["deliveries"]] == [
        ("telegram-example", "sent", "open")
    ]
    assert client.post(f"/api/v1/alerts/{a1.id}/read").json()["unread"] is False
    assert client.get("/api/v1/alerts/summary").json()["unread"] == 2
    assert client.post("/api/v1/alerts/read-all").json()["unread"] == 0

    # Closing by hand: lasting only, once, audited; the channel that got the opening message
    # hears that an administrator closed it (not "resolved": the problem may still be there).
    r = client.post(f"/api/v1/alerts/{a3.id}/close")
    assert (r.status_code, r.json()["code"]) == (409, "not_lasting")
    r = client.post(f"/api/v1/alerts/{a1.id}/close")
    assert r.status_code == 200 and r.json()["closed_by"] == "user"
    assert client.post(f"/api/v1/alerts/{a1.id}/close").json()["code"] == "already_closed"
    deliver(client, c)
    text = rx.requests[-1].json()["text"]
    assert text.startswith("Closed by an administrator · Node node-example unreachable since")
    assert "Resolved" not in text and "reachable again" not in text
    assert client.get(f"/api/v1/alerts/{UUID(int=1)}").status_code == 404
    events = client.get("/api/v1/alerts/events").json()
    assert len(events) == 27 and events[0] == {
        "id": "stack_not_restarted",
        "severity": "critical",
        "kind": "lasting",
    }


def test_delivery_failure_is_shown(
    env: tuple[TestClient, Admin], c: Clock, rx: FakeReceiver
) -> None:
    client, _admin = env
    body = telegram_body(rx)
    body["telegram"]["token"] = "987654321:test-only-wrong-token-DDDD"  # noqa: S105
    channel = client.post("/api/v1/alerts/channels", json=body).json()
    alert = call(
        client, lambda db: alerts.raise_alert(db, EventId.NODE_UNREACHABLE, "node:1", {"node": "n"})
    )
    for _ in range(4):
        deliver(client, c)
        c.advance(minutes=10)
        client.get("/api/v1/alerts/summary")  # keeps the session active
    item = client.get("/api/v1/alerts").json()["items"][0]
    assert item["id"] == str(alert.id) and item["delivery_failed"] is True
    listed = client.get("/api/v1/alerts/channels").json()[0]
    assert listed["id"] == channel["id"] and listed["failed_deliveries"] == 1
    assert listed["last_error"] == "telegram_refused"


def test_settings(env: tuple[TestClient, Admin]) -> None:
    client, _admin = env
    assert client.get("/api/v1/alerts/settings").json() == {"web_url": None, "retention_days": 90}
    r = client.patch(
        "/api/v1/alerts/settings",
        json={"web_url": "https://ferryway.example.test/", "retention_days": 30},
    )
    assert r.json() == {"web_url": "https://ferryway.example.test", "retention_days": 30}
    for bad in ({"web_url": "javascript:alert(1)"}, {"retention_days": 1}):
        assert client.patch("/api/v1/alerts/settings", json=bad).status_code == 422
    assert client.patch("/api/v1/alerts/settings", json={"web_url": None}).json()["web_url"] is None


# --- health ------------------------------------------------------------------------------------


def test_health(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code), other_client(client) as anonymous:
        r = anonymous.get("/api/v1/health")
        assert (r.status_code, r.json()) == (200, {"status": "setup"})
        complete_setup(client, code, c)
        r = anonymous.get("/api/v1/health")
        assert (r.status_code, r.json()) == (200, {"status": "ok"})
        assert r.headers["Cache-Control"] == "no-store"
        # Another central took the lease: unhealthy.
        runtime = client.app.state.runtime  # type: ignore[attr-defined]
        holder = runtime.lease.holder
        runtime.lease.holder = UUID(int=7)
        try:
            r = anonymous.get("/api/v1/health")
            assert (r.status_code, r.json()) == (503, {"status": "unavailable"})
        finally:
            runtime.lease.holder = holder
        # Stage 8: the round scheduler is one of the background tasks the health check watches,
        # and the rounds raise their alerts and pings through stage 7.
        tasks = client.app.state.background_tasks  # type: ignore[attr-defined]
        assert "ScheduleService.run" in [t.get_coro().__qualname__ for t in tasks]
        assert isinstance(runtime.schedule_alerts, AlertScheduleHooks)
        assert runtime.round_ping is ping.round_ping
        # Stage 9: the maintenance lanes and ticker are watched too; maintenance raises its
        # alerts through stage 7, waits for the rounds, and its forget runs after each round
        # before the catalog copy.
        names = [t.get_coro().__qualname__ for t in tasks]
        assert "MaintenanceService._ticker" in names
        assert "MaintenanceService._lane" in names
        assert isinstance(runtime.maintenance_alerts, AlertMaintenanceHooks)
        assert runtime.rounds_gate is runtime.schedules
        assert [h.__qualname__ for h in schedule_hooks.registered()] == ["for_stacks.<locals>.hook"]
        # Stage 10: the restore sweep is watched, restores raise their alerts through stage 7,
        # and stage 9 keeps the copies of started restores.
        assert "RestoreService.run" in names
        assert isinstance(runtime.restore_alerts, AlertRestoreHooks)
        # Outermost the copies of open restore tests (phase 3), then migrations, then restores.
        assert isinstance(runtime.copies_in_use, OpenTestCopies)
        assert isinstance(runtime.copies_in_use.inner, OpenMigrationCopies)
        assert isinstance(runtime.copies_in_use.inner.inner, OpenRestoreCopies)
        # Phase 2: the migration sweep is watched and raises its alerts through stage 7.
        assert "MigrationService.run" in names
        assert isinstance(runtime.migration_alerts, AlertMigrationHooks)


# --- wired hooks -------------------------------------------------------------------------------


def test_failed_sign_ins_alert(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    with other_client(client, headers=dict(CSRF)) as browser:
        for _ in range(5):
            r = browser.post(
                "/api/v1/auth/login",
                json={"username": ADMIN_NAME, "password": "test-only-wrong-pass"},
            )
            assert r.status_code == 401
        items = client.get("/api/v1/alerts").json()["items"]
        assert [(i["event"], i["severity"], i["params"]["user"]) for i in items] == [
            ("failed_logins", "medium", ADMIN_NAME)
        ]
        c.advance(minutes=6)
        login(browser, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    assert client.get("/api/v1/alerts").json()["items"] == []
    closed = client.get("/api/v1/alerts", params={"state": "closed"}).json()["items"]
    assert closed[0]["event"] == "failed_logins" and closed[0]["closed_by"] == "system"


def test_monitor_alerts_are_reconciled(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, _admin = env
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    assert client.portal is not None

    async def add_node(db: Any) -> Node:
        node = Node(name="node-example")
        db.add(node)
        await db.flush()
        db.add(
            Certificate(
                node_id=node.id,
                serial="ab01",
                fingerprint_sha256="0" * 64,
                not_before=c.now - timedelta(days=80),
                not_after=c.now + timedelta(days=10),
                status="active",
            )
        )
        return node

    node = call(client, add_node)
    client.portal.call(monitor.tick, c.now)
    events = {i["event"] for i in client.get("/api/v1/alerts").json()["items"]}
    assert events == {"certificate_not_renewed"}
    c.advance(minutes=10)
    client.portal.call(monitor.tick, c.now)
    client.portal.call(monitor.tick, c.now)
    items = client.get("/api/v1/alerts").json()["items"]
    assert sorted(i["event"] for i in items) == ["certificate_not_renewed", "node_unreachable"]
    unreachable = next(i for i in items if i["event"] == "node_unreachable")
    assert unreachable["occurrences"] == 1 and unreachable["params"]["node"] == "node-example"

    # The certificate is renewed and the node revoked: both alerts close.
    async def settle(db: Any) -> None:
        cert = await db.scalar(select(Certificate).where(Certificate.node_id == node.id))
        cert.status = "superseded"
        row = await db.get(Node, node.id)
        row.status = "revoked"

    call(client, settle)
    client.portal.call(monitor.tick, c.now)
    assert client.get("/api/v1/alerts").json()["items"] == []
    with session_of(client) as db:
        assert {a.status for a in db(select(Alert))} == {"closed"}


def test_monitor_retries_and_reopens(
    env: tuple[TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _admin = env
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    assert client.portal is not None

    async def add_node(db: Any) -> Node:
        node = Node(name="node-example")
        db.add(node)
        return node

    call(client, add_node)
    client.portal.call(monitor.tick, c.now)  # the unreachable period starts
    c.advance(minutes=10)
    real = alerts.node_unreachable

    async def failing(*_args: Any) -> Any:
        raise RuntimeError("database unavailable")

    # A failed write: the next tick raises the alert.
    monkeypatch.setattr(alerts, "node_unreachable", failing)
    with pytest.raises(RuntimeError):
        client.portal.call(monitor.tick, c.now)
    monkeypatch.setattr(alerts, "node_unreachable", real)
    client.portal.call(monitor.tick, c.now)
    (item,) = client.get("/api/v1/alerts").json()["items"]
    assert item["event"] == "node_unreachable"
    # Closed by hand while the node is still unreachable: the next check opens a new alert.
    r = client.post(f"/api/v1/alerts/{item['id']}/close")
    assert r.status_code == 200 and r.json()["closed_by"] == "user"
    assert client.post(f"/api/v1/alerts/{item['id']}/close").json()["code"] == "already_closed"
    client.portal.call(monitor.tick, c.now)
    (again,) = client.get("/api/v1/alerts").json()["items"]
    assert again["event"] == "node_unreachable" and again["id"] != item["id"]


# --- leak ----------------------------------------------------------------------------------------


def test_channel_secrets_never_leak(
    env: tuple[TestClient, Admin], c: Clock, rx: FakeReceiver, caplog: pytest.LogCaptureFixture
) -> None:
    client, _admin = env
    responses: list[str] = []

    def keep(r: Any) -> Any:
        responses.append(r.text + str(dict(r.headers)))
        return r

    keep(client.post("/api/v1/alerts/channels", json=telegram_body(rx)))
    wh = keep(
        client.post("/api/v1/alerts/channels", json={**webhook_body(rx), "min_severity": "medium"})
    ).json()
    keep(
        client.patch(
            f"/api/v1/alerts/channels/{wh['id']}",
            json={
                "webhook": {
                    "url": f"{rx.url}/x?apikey={URL_SECRET}",
                    "headers": [{"name": "X-Api-Key"}],
                }
            },
        )
    )
    for ch in keep(client.get("/api/v1/alerts/channels")).json():
        keep(client.post(f"/api/v1/alerts/channels/{ch['id']}/test"))
    call(
        client, lambda db: alerts.raise_alert(db, EventId.NODE_UNREACHABLE, "node:1", {"node": "n"})
    )
    deliver(client, c)
    keep(client.get("/api/v1/alerts"))
    alert_id = client.get("/api/v1/alerts").json()["items"][0]["id"]
    keep(client.get(f"/api/v1/alerts/{alert_id}"))
    keep(client.get("/api/v1/audit"))
    assert len(rx.requests) >= 4
    logs = "\n".join(r.getMessage() for r in caplog.records)
    with session_of(client) as db:
        audit_rows = str([(e.action, e.target, e.detail) for e in db(select(AuditEntry))])
        alert_rows = str([(a.params, a.key) for a in db(select(Alert))])
        delivery_rows = str([(d.last_error,) for d in db(select(AlertDelivery))])
        summaries = str([ch.summary for ch in db(select(AlertChannel))])
    for secret in SECRETS:
        for where, text in [
            ("responses", "\n".join(responses)),
            ("logs", logs),
            ("audit", audit_rows),
            ("alerts", alert_rows + delivery_rows),
            ("summary", summaries),
        ]:
            assert secret not in text, (secret, where)
