"""Backup rounds API (stage 8): validation and error codes, the installation zone default,
write-only ping URLs (never in a response, a log line, an audit entry or the database in
clear), keep/remove/replace, items, preview notes, warnings, settings, run now, runs, cancel,
the stack page list, roles, and stack deletion."""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Node, Stack, StackKind, StackStatus
from ferryway_central.db.models_schedules import Schedule, ScheduleRun
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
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
from tests.test_leak import _dump_database

MARKER = "s8-leak-marker-7f3a"
SUCCESS = f"https://monitor.example.test:8443/api/push/{MARKER}-ok?status=up"
FAILURE = f"http://user:{MARKER}@monitor.example.test/api/push/{MARKER}-ko"
OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


class Env:
    def __init__(self, client: TestClient, admin: Admin, c: Clock, url: str) -> None:
        self.client, self.admin, self.c, self.url = client, admin, c, url
        self.responses: list[str] = []

    def call(self, method: str, path: str, **kw: Any) -> Any:
        r = self.client.request(method, f"/api/v1{path}", **kw)
        self.responses.append(r.text)
        return r

    def rows(self, statement: Any) -> list[Any]:
        with session_of(self.client) as db:
            return db(statement)

    def add_stacks(self, *names: str, node: str = "node-example") -> list[str]:
        runtime = self.client.app.state.runtime  # type: ignore[attr-defined]

        async def _add() -> list[str]:
            async with runtime.session_factory() as db:
                found = await db.scalar(select(Node).where(Node.name == node))
                if found is None:
                    found = Node(name=node)
                    db.add(found)
                    await db.flush()
                ids = []
                for name in names:
                    stack = Stack(
                        node_id=found.id,
                        key=f"compose:{name}",
                        kind=StackKind.COMPOSE.value,
                        name=name,
                    )
                    db.add(stack)
                    ids.append(str(stack.id))
                await db.commit()
                return ids

        assert self.client.portal is not None
        return self.client.portal.call(_add)

    def create(self, stacks: list[str], **kw: Any) -> Any:
        body = {"name": "nightly-example", "time": "02:30", "weekdays": [0, 1, 2, 3, 4]}
        body.update(stack_ids=stacks, **kw)
        return self.call("POST", "/schedules", json=body)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    caplog.set_level(logging.INFO)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield Env(client, admin, c, database_url)


def test_create_validation_codes(env: Env) -> None:
    stacks = env.add_stacks("app-example", "db-example")
    cases: list[tuple[dict[str, Any], int, str]] = [
        ({"time": "2:30"}, 422, "invalid_time"),
        ({"time": "٠٢:٣٠"}, 422, "invalid_time"),
        ({"time": "24:00"}, 422, "invalid_time"),
        ({"weekdays": []}, 422, "invalid_weekdays"),
        ({"weekdays": [1, 1]}, 422, "invalid_weekdays"),
        ({"weekdays": [7]}, 422, "invalid_weekdays"),
        ({"weekdays": [True]}, 422, "invalid_weekdays"),
        ({"time_zone": "Mars/Base"}, 422, "unknown_time_zone"),
        ({"time_zone": "localtime"}, 422, "unknown_time_zone"),
        ({"ping_success_url": "ftp://monitor.example.test/x"}, 422, "invalid_ping_url"),
        ({"ping_failure_url": "https:///nohost"}, 422, "invalid_ping_url"),
        ({"ping_failure_url": "https://" + "a" * 2050 + ".test"}, 422, "invalid_ping_url"),
        ({"ping_success_url": "https://monitor.example.test/p#frag"}, 422, "invalid_ping_url"),
        ({"stack_ids": [str(UUID(int=1))]}, 422, "unknown_stack"),
        ({"stack_ids": [stacks[0], stacks[0]]}, 422, "duplicate_stack"),
        ({"stack_ids": []}, 422, "empty_schedule"),
        ({"name": "   "}, 422, "invalid_name"),
    ]
    for override, status, code in cases:
        body = {"name": "nightly-example", "time": "02:30", "weekdays": [0], "stack_ids": stacks}
        body.update(override)
        r = env.call("POST", "/schedules", json=body)
        assert (r.status_code, r.json().get("code")) == (status, code), (override, r.text)
    r = env.create(stacks)
    assert r.status_code == 201, r.text
    r = env.create(stacks, name="NIGHTLY-example")
    assert (r.status_code, r.json()["code"]) == (409, "name_taken")
    too_many = [str(UUID(int=i + 10)) for i in range(501)]
    r = env.create(too_many, name="big-example")
    assert r.json()["code"] == "too_many_stacks"
    body = {"name": "x", "time": "01:00", "weekdays": [0], "extra": 1}
    r = env.call("POST", "/schedules", json=body)
    assert r.status_code == 422


def test_name_unique_without_case_also_in_a_race(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from ferryway_central.api import schedules as api

    stacks = env.add_stacks("app-example")
    assert env.create(stacks, name="Ñightly-example").status_code == 201
    r = env.create(stacks, name="ñIGHTLY-EXAMPLE")  # casefolded, not only ASCII
    assert (r.status_code, r.json()["code"]) == (409, "name_taken")
    # Two creates race: both pass the check, the unique index refuses the second (409).
    real = api._name_free
    calls: list[str] = []

    async def first_blind(db: Any, name: str, own: Any = None) -> None:
        calls.append(name)
        if len(calls) > 1:
            await real(db, name, own)

    monkeypatch.setattr(api, "_name_free", first_blind)
    r = env.create(stacks, name="ÑIGHTLY-example")
    assert (r.status_code, r.json()["code"]) == (409, "name_taken")
    other = env.create(stacks, name="other-example").json()["id"]
    calls.clear()
    r = env.call("PATCH", f"/schedules/{other}", json={"name": "ñightly-EXAMPLE"})
    assert (r.status_code, r.json()["code"]) == (409, "name_taken")
    assert len(env.rows(select(Schedule))) == 2


def test_zone_defaults_to_installation(env: Env) -> None:
    stacks = env.add_stacks("app-example")
    r = env.create(stacks)
    body = r.json()
    assert body["time_zone"] == "Europe/Rome"  # the wizard's zone (tests.helpers.GLOBALS)
    assert body["next_run_local"].endswith(("+01:00", "+02:00"))
    assert len(body["next_runs"]) == 5
    r = env.create(stacks, name="ny-example", time_zone="America/New_York")
    assert r.json()["time_zone"] == "America/New_York"


def test_ping_urls_write_only_and_never_leak(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    stacks = env.add_stacks("app-example")
    r = env.create(stacks, ping_success_url=SUCCESS, ping_failure_url=FAILURE)
    assert r.status_code == 201, r.text
    body = r.json()
    sid = body["id"]
    assert (body["ping_success_set"], body["ping_success_hint"]) == (
        True,
        "https://monitor.example.test:8443",
    )
    assert (body["ping_failure_set"], body["ping_failure_hint"]) == (
        True,
        "http://monitor.example.test",
    )
    # Omitted keeps, null removes, a value replaces.
    r = env.call("PATCH", f"/schedules/{sid}", json={"name": "renamed-example"})
    assert r.json()["ping_success_set"] and r.json()["ping_failure_set"]
    r = env.call("PATCH", f"/schedules/{sid}", json={"ping_failure_url": None})
    assert r.json()["ping_failure_set"] is False and r.json()["ping_failure_hint"] is None
    r = env.call(
        "PATCH", f"/schedules/{sid}", json={"ping_success_url": "https://other.example.test/p"}
    )
    assert r.json()["ping_success_hint"] == "https://other.example.test"
    r = env.call("PATCH", f"/schedules/{sid}", json={"ping_success_url": SUCCESS})
    for path in ("/schedules", f"/schedules/{sid}", f"/schedules/{sid}/runs", "/schedule-runs"):
        env.call("GET", path)
    run = env.call("POST", f"/schedules/{sid}/run")
    assert run.status_code == 202
    env.call("GET", f"/schedule-runs/{run.json()['run_id']}")
    env.call("GET", "/audit?limit=200")
    for text in env.responses:
        assert MARKER not in text
    assert MARKER not in caplog.text
    details = [str(e.detail) for e in env.rows(select(AuditEntry))]
    assert not any(MARKER in d for d in details)
    assert any(e.action == "schedule.update" for e in env.rows(select(AuditEntry)))
    assert env.client.portal is not None
    dump = env.client.portal.call(_dump_database, env.url)
    assert not any(MARKER in value for value in dump)
    (row,) = env.rows(select(Schedule))
    assert row.ping_success_url is not None and MARKER.encode() not in row.ping_success_url


def test_patch_timing_items_delete(env: Env) -> None:
    a, b = env.add_stacks("app-example", "db-example")
    sid = env.create([a]).json()["id"]
    (before,) = env.rows(select(Schedule))
    env.c.advance(minutes=5)
    r = env.call("PATCH", f"/schedules/{sid}", json={"name": "renamed-example"})
    (same,) = env.rows(select(Schedule))
    assert same.active_since == before.active_since  # a rename does not move it
    r = env.call("PATCH", f"/schedules/{sid}", json={"time": "03:15", "weekdays": [5, 6]})
    assert (r.json()["time"], r.json()["weekdays"]) == ("03:15", [5, 6])
    (moved,) = env.rows(select(Schedule))
    assert moved.active_since > before.active_since
    r = env.call("PUT", f"/schedules/{sid}/items", json={"stack_ids": [b, a]})
    assert [i["stack_name"] for i in r.json()["items"]] == ["db-example", "app-example"]
    r = env.call("PUT", f"/schedules/{sid}/items", json={"stack_ids": []})
    assert r.json()["code"] == "empty_schedule"
    env.call("PATCH", f"/schedules/{sid}", json={"enabled": False})
    r = env.call("PUT", f"/schedules/{sid}/items", json={"stack_ids": []})
    assert r.status_code == 200 and r.json()["items"] == []
    r = env.call("PATCH", f"/schedules/{sid}", json={"enabled": True})
    assert r.json()["code"] == "empty_schedule"
    r = env.call("DELETE", f"/schedules/{sid}", json={"name": "wrong"})
    assert r.json()["code"] == "name_mismatch"
    env.call("PATCH", f"/schedules/{sid}", json={"ping_failure_url": FAILURE})
    r = env.call("DELETE", f"/schedules/{sid}", json={"name": "renamed-example"})
    assert r.status_code == 200
    # A deleted round keeps no sealed URL (nor its hint) in the database or the catalog.
    (gone,) = env.rows(select(Schedule))
    assert (gone.ping_failure_url, gone.ping_failure_hint) == (None, None)
    assert env.call("GET", f"/schedules/{sid}").status_code == 404
    assert env.call("GET", "/schedules").json() == []
    # The name is free again.
    assert env.create([a], name="renamed-example").status_code == 201
    actions = [e.action for e in env.rows(select(AuditEntry))]
    for action in (
        "schedule.create",
        "schedule.update",
        "schedule.items_update",
        "schedule.delete",
    ):
        assert action in actions


def test_preview_notes_shifted_and_repeated(env: Env) -> None:
    env.c.now = env.c.now.replace(year=2027, month=3, day=20)
    login(env.client, env.c, ADMIN_NAME, ADMIN_PASSWORD, env.admin.secret)
    r = env.call(
        "GET",
        "/schedules/preview",
        params={"time": "02:30", "weekdays": [6], "time_zone": "Europe/Rome"},
    )
    assert r.status_code == 200, r.text
    first = r.json()[1]
    assert first["local"].startswith("2027-03-28T03:00") and first["shifted"] is True
    env.c.now = env.c.now.replace(month=10, day=25)
    login(env.client, env.c, ADMIN_NAME, ADMIN_PASSWORD, env.admin.secret)
    r = env.call("GET", "/schedules/preview", params={"time": "02:30", "weekdays": [6]})
    run = r.json()[0]
    assert run["local"] == "2027-10-31T02:30:00+02:00" and run["repeated"] is True
    assert r.json()[1]["repeated"] is False
    r = env.call("GET", "/schedules/preview", params={"time": "2:30", "weekdays": [6]})
    assert r.json()["code"] == "invalid_time"


def test_warnings(env: Env) -> None:
    a, b = env.add_stacks("app-example", "db-example")
    (c3,) = env.add_stacks("x-example", node="node-two")
    (c4,) = env.add_stacks("y-example", node="node-three")

    async def _missing() -> None:
        runtime = env.client.app.state.runtime  # type: ignore[attr-defined]
        async with runtime.session_factory() as db:
            stack = await db.get(Stack, UUID(b))
            assert stack is not None
            stack.status = StackStatus.MISSING.value
            await db.commit()

    assert env.client.portal is not None
    env.client.portal.call(_missing)
    sid = env.create([a, b, c3, c4]).json()["id"]
    other = env.create([a], name="other-example").json()
    first = env.call("GET", f"/schedules/{sid}").json()
    codes = {(w["code"], w.get("stack_name") or w.get("node_name")) for w in first["warnings"]}
    assert ("same_time_overlap", "app-example") in codes
    assert ("stack_missing", "db-example") in codes
    assert ("no_destination", "app-example") in codes
    assert ("node_not_connected", "node-example") in codes
    cap = [w for w in first["warnings"] if w["code"] == "more_nodes_than_cap"]
    assert cap == [{**cap[0], "count": 3, "cap": 2}]
    assert other["warnings"]


def test_settings(env: Env) -> None:
    r = env.call("GET", "/schedules/settings")
    assert r.json() == {
        "max_parallel_nodes": 2,
        "queue_wait_minutes": 60,
        "installation_time_zone": "Europe/Rome",
    }
    r = env.call("PATCH", "/schedules/settings", json={"max_parallel_nodes": 3})
    assert r.status_code == 422
    r = env.call("PATCH", "/schedules/settings", json={"queue_wait_minutes": 4})
    assert r.status_code == 422
    body = {"max_parallel_nodes": 1, "queue_wait_minutes": 90}
    r = env.call("PATCH", "/schedules/settings", json=body)
    assert (r.json()["max_parallel_nodes"], r.json()["queue_wait_minutes"]) == (1, 90)
    assert "schedule.settings_update" in [e.action for e in env.rows(select(AuditEntry))]


def test_cap_stored_before_the_decision_reads_as_two(env: Env) -> None:
    """A value stored before the cap of 2 (1 to 16 were allowed) still works."""
    from ferryway_central.clock import utcnow
    from ferryway_central.db.models import Setting

    runtime = env.client.app.state.runtime  # type: ignore[attr-defined]

    async def store_old() -> None:
        async with runtime.session_factory() as db:
            db.add(Setting(key="schedule.max_parallel_nodes", value=5, updated_at=utcnow()))
            await db.commit()

    assert env.client.portal is not None
    env.client.portal.call(store_old)
    r = env.call("GET", "/schedules/settings")
    assert r.status_code == 200 and r.json()["max_parallel_nodes"] == 2, r.text
    (a,) = env.add_stacks("app-example")
    sid = env.create([a], enabled=False).json()["id"]
    r = env.call("POST", f"/schedules/{sid}/run")
    assert r.status_code == 202, r.text
    [run] = env.rows(select(ScheduleRun))
    assert run.max_parallel_nodes == 2


def test_run_now_runs_cancel_and_stack_page(env: Env) -> None:
    (a,) = env.add_stacks("app-example")
    sid = env.create([a], enabled=False).json()["id"]
    r = env.call("POST", f"/schedules/{sid}/run")
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    r = env.call("POST", f"/schedules/{sid}/run")
    assert (r.status_code, r.json()["code"]) == (409, "run_in_progress")
    runs = env.call("GET", f"/schedules/{sid}/runs").json()
    assert [(x["id"], x["trigger"], x["requested_by_name"]) for x in runs] == [
        (run_id, "manual", ADMIN_NAME)
    ]
    assert env.call("GET", "/schedule-runs").json()[0]["schedule_name"] == "nightly-example"
    detail = env.call("GET", f"/schedule-runs/{run_id}").json()
    assert detail["status"] == "running"
    r = env.call("POST", f"/schedule-runs/{run_id}/cancel")
    assert r.status_code == 202
    (row,) = env.rows(select(ScheduleRun))
    assert row.cancel_requested_at is not None
    stack_rounds = env.call("GET", f"/stacks/{a}/schedules").json()
    assert [(s["id"], s["enabled"], s["position"]) for s in stack_rounds] == [(sid, False, 0)]
    actions = [e.action for e in env.rows(select(AuditEntry))]
    assert "schedule_run.request" in actions and "schedule_run.cancel" in actions
    assert env.call("GET", f"/schedule-runs/{UUID(int=5)}").status_code == 404


def test_observer_reads_only(env: Env) -> None:
    (a,) = env.add_stacks("app-example")
    sid = env.create([a]).json()["id"]
    r = env.call(
        "POST",
        "/users",
        json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 201, r.text
    with other_client(env.client, headers={"X-Requested-With": "ferryway"}) as obs:
        enrol_user(obs, env.c, OBSERVER, OBSERVER_PASSWORD)
        assert obs.get("/api/v1/schedules").status_code == 200
        assert obs.get(f"/api/v1/schedules/{sid}").status_code == 200
        assert obs.get("/api/v1/schedules/settings").status_code == 200
        for method, path, body in (
            ("POST", "/schedules", {"name": "x", "time": "01:00", "weekdays": [0]}),
            ("PATCH", f"/schedules/{sid}", {"enabled": False}),
            ("PUT", f"/schedules/{sid}/items", {"stack_ids": [a]}),
            ("DELETE", f"/schedules/{sid}", {"name": "nightly-example"}),
            ("POST", f"/schedules/{sid}/run", None),
            ("PATCH", "/schedules/settings", {"max_parallel_nodes": 1}),
        ):
            r = obs.request(method, f"/api/v1{path}", json=body)
            assert r.status_code == 403, (method, path, r.text)
        r = obs.get("/api/v1/schedules/preview", params={"time": "01:00", "weekdays": [0]})
        assert r.status_code == 403


def test_stack_deletion_disables_an_empty_round(env: Env) -> None:
    (a,) = env.add_stacks("gone-example")
    sid = env.create([a]).json()["id"]

    async def _missing() -> None:
        runtime = env.client.app.state.runtime  # type: ignore[attr-defined]
        async with runtime.session_factory() as db:
            stack = await db.get(Stack, UUID(a))
            assert stack is not None
            stack.status = StackStatus.MISSING.value
            await db.commit()

    assert env.client.portal is not None
    env.client.portal.call(_missing)
    r = env.call("DELETE", f"/stacks/{a}", json={"name": "gone-example"})
    assert r.status_code == 200, r.text
    body = env.call("GET", f"/schedules/{sid}").json()
    assert (body["enabled"], body["items"]) == (False, [])
