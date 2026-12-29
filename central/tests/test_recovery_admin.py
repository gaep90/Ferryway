"""Admin recovery API without restic: roles on the /recovery routes, the routes with no
destination configured, and the recovery hold (owner decision of 11 Dec)."""

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock, settings_store
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry
from ferryway_central.db.models_alerts import Alert
from ferryway_central.recovery import compare, hold
from ferryway_central.recovery.locations import DestinationAccess
from tests.helpers import (
    CSRF,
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
from tests.recovery_fixtures import keyset, local_access

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value

ROUTES = [
    ("GET", "/api/v1/recovery/catalog"),
    ("POST", "/api/v1/recovery/catalog/copy"),
    ("GET", "/api/v1/recovery/report"),
    ("POST", "/api/v1/recovery/compare"),
    ("GET", "/api/v1/recovery/hold"),
    ("POST", "/api/v1/recovery/hold/confirm"),
]


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


def test_admin_endpoints_need_an_admin(
    tmp_path: Path, database_url: str, c: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(data_dir=tmp_path / "solo", database_url=database_url)
    with running(settings, caplog) as (client, code):
        assert client.get("/api/v1/recovery/report").status_code == 503
        admin = complete_setup(client, code, c)
        for method, url in ROUTES:
            assert client.request(method, url).status_code == 401, url
        login(client, c, admin.username, admin.password, admin.secret)
        assert client.get("/api/v1/recovery/report").json() == {"report": None}
        r = client.get("/api/v1/recovery/catalog")
        assert r.status_code == 200 and r.json()["state"] == {} and r.json()["keep"] == 30
        r = client.post("/api/v1/recovery/catalog/copy")
        assert r.status_code == 200 and r.json() == {"results": []}  # no destination yet
        r = client.post("/api/v1/recovery/catalog/copy", json={"recreate": "dest-1"})
        assert r.status_code == 200 and r.json() == {"results": []}
        r = client.post("/api/v1/recovery/catalog/copy", json={"other": 1})
        assert r.status_code == 422
        r = client.post("/api/v1/recovery/compare")
        assert r.status_code == 200
        assert r.json()["report"]["destinations"] == []

        # An observer is refused on every route, and each refusal is audited.
        r = client.post(
            "/api/v1/users",
            json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 201, r.text
        with other_client(client, headers=dict(CSRF)) as obs:
            enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
            assert obs.get("/api/v1/auth/me").status_code == 200
            for method, url in ROUTES:
                r = obs.request(method, url)
                assert r.status_code == 403, url
                assert "admin role" in r.json()["detail"]
        with session_of(client) as db:
            denied = db(
                select(AuditEntry).where(
                    AuditEntry.action == "auth.forbidden", AuditEntry.actor_name == OBSERVER
                )
            )
            requests = db(select(AuditEntry).where(AuditEntry.action == "catalog.copy_request"))
        assert {e.detail["path"] for e in denied if e.detail} == {u for _m, u in ROUTES}
        assert len(requests) == 2  # only the admin's


async def test_the_comparison_leaves_the_database_free_while_it_reads_the_destinations(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """restic can take minutes there: heartbeats, alerts and checks write meanwhile."""
    free: list[bool] = []

    async def probe(access: DestinationAccess, *_: Any, **__: Any) -> compare.DestinationProbe:
        free.append(not session.in_transaction())
        return compare.DestinationProbe(None, access.describe(), checked=True)

    monkeypatch.setattr(compare, "probe_destination", probe)
    access = local_access(Path("/srv/example"))
    async with session_factory() as session:
        await settings_store.get(session, compare.REPORT)  # as the callers do
        report = await compare.run_comparison(session, keyset(), [access])
        await session.commit()
        assert await settings_store.get(session, compare.REPORT) == report
    assert free == [True]


def _hold(client: TestClient) -> None:
    """Put the running central in the state a restore from the catalog leaves."""
    runtime = client.app.state.runtime  # type: ignore[attr-defined]

    async def go() -> None:
        async with runtime.session_factory() as s:
            value = hold.initial_value(snapshot_id="ab" * 32, catalog_created_at=clock.utcnow())
            await settings_store.set_value(s, hold.HOLD, value)
            await hold.ensure_alert(s)
            await s.commit()

    assert client.portal is not None
    client.portal.call(go)


def test_recovery_hold_refuses_work_until_an_admin_confirms(
    tmp_path: Path, database_url: str, c: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(data_dir=tmp_path / "held", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, admin.username, admin.password, admin.secret)
        assert client.get("/api/v1/recovery/hold").json()["held"] is False
        _hold(client)
        state = client.get("/api/v1/recovery/hold").json()
        assert state["held"] is True and state["since"] and state["catalog_created_at"]

        r = client.post("/api/v1/recovery/catalog/copy")
        assert (r.status_code, r.json()["code"]) == (409, "recovery_hold")
        r = client.post("/api/v1/maintenance/run")
        assert (r.status_code, r.json()["code"]) == (409, "recovery_hold")

        # The confirmation needs a fresh code; a refused one changes nothing.
        r = client.post("/api/v1/recovery/hold/confirm")
        assert r.status_code == 403 and r.headers["X-Ferryway-Step-Up"] == "required"
        assert client.get("/api/v1/recovery/hold").json()["held"] is True
        r = client.post("/api/v1/recovery/hold/confirm", headers=step_up(c, admin.secret))
        assert r.status_code == 200 and r.json()["held"] is False
        # Already released: answered as it is.
        r = client.post("/api/v1/recovery/hold/confirm", headers=step_up(c, admin.secret))
        assert r.status_code == 200 and r.json()["held"] is False

        r = client.post("/api/v1/recovery/catalog/copy")
        assert r.status_code == 200 and r.json() == {"results": []}
        with session_of(client) as db:
            alerts = db(select(Alert).where(Alert.event == "recovery_hold"))
            released = db(select(AuditEntry).where(AuditEntry.action == "recovery.hold_release"))
        assert [(a.status, a.severity) for a in alerts] == [("closed", "high")]
        assert len(released) == 1 and released[0].actor_name == admin.username


async def test_hold_state_alert_and_release(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The stored hold, its alert (raised once, not counted at every start) and the release
    (seen at once in the same session)."""
    stored = hold.SettingHold()
    async with session_factory() as db:
        assert await stored.held(db) is False
        assert await hold.ensure_alert(db) is False
        value = hold.initial_value(snapshot_id="cd" * 32, catalog_created_at=clock.utcnow())
        await settings_store.set_value(db, hold.HOLD, value)
        assert await stored.held(db) is True
        assert await hold.ensure_alert(db) is True
        assert await hold.ensure_alert(db) is True
        await db.commit()
    async with session_factory() as db:
        (alert,) = list(await db.scalars(select(Alert).where(Alert.event == "recovery_hold")))
        assert (alert.status, alert.severity, alert.occurrences, alert.key) == (
            "open",
            "high",
            1,
            "recovery",
        )
        assert alert.params["since"] == value["since"]
        assert await hold.release(db) == value
        assert await stored.held(db) is False
        assert await hold.release(db) is None
        await db.commit()
    async with session_factory() as db:
        assert await stored.held(db) is False
        (alert,) = list(await db.scalars(select(Alert).where(Alert.event == "recovery_hold")))
        assert alert.status == "closed"


async def test_a_second_confirmation_removes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two administrators confirm at once: the one that comes second, even with the hold
    still in its session, removes nothing (``release`` answers None, the route rolls back:
    no code spent, no second audit entry)."""
    value = hold.initial_value(snapshot_id="ef" * 32, catalog_created_at=clock.utcnow())
    async with session_factory() as db:
        await settings_store.set_value(db, hold.HOLD, value)
        await db.commit()
    async with session_factory() as first, session_factory() as second:
        assert await hold.state(second) == value  # the second request has read it
        await second.commit()
        assert await hold.release(first) == value
        await first.commit()
        assert await hold.release(second) is None
        await second.rollback()
    async with session_factory() as db:
        assert await hold.state(db) is None


async def test_inherited_operations_are_those_before_the_cutoff(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The cutoff is the later of the restore's time and the catalog's (rows of the old
    central carry its clock); not held: nothing is inherited."""
    from datetime import timedelta

    stored = hold.SettingHold()
    now = clock.utcnow()
    async with session_factory() as db:
        assert await stored.cutoff(db) is None
        assert await hold.inherited(stored, db, now - timedelta(days=1)) is False
        ahead = now + timedelta(minutes=3)  # the old central's clock was ahead
        value = hold.initial_value(snapshot_id="ab" * 32, catalog_created_at=ahead, now=now)
        await settings_store.set_value(db, hold.HOLD, value)
        assert await stored.cutoff(db) == ahead.replace(microsecond=0)
        assert await hold.inherited(stored, db, now + timedelta(minutes=2)) is True
        assert await hold.inherited(stored, db, now + timedelta(minutes=4)) is False
        await db.rollback()
    assert hold.cutoff_of({}) > now + timedelta(days=365 * 1000)
