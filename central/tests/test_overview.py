"""Overview (stage 12, ``GET /overview``): the recent-copy rule, stacks in no enabled round,
missing and removed stacks left out, the newest finished or skipped run, unreachable nodes,
destination space, open alerts, maintenance counts, and every role reads it. Values are
invented (node-example, example.test)."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import overview as ov
from ferryway_central.config import Settings
from ferryway_central.db.models import Node, NodeStatus, Stack, StackStatus
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_maintenance import RepositoryCheckState
from ferryway_central.db.models_schedules import (
    RunStatus,
    RunTrigger,
    Schedule,
    ScheduleItem,
    ScheduleRun,
)
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    step_up,
)
from tests.maintenance_fixtures import World, add_copy, add_stack, hexid, make_world
from tests.schedules_fixtures import FakeHub

# Wednesday 13 January 2027, 10:00 UTC. The round runs every day at 02:30 Europe/Rome
# (01:30 UTC in winter): its last run is 2027-01-13 01:30 UTC.
NOW = datetime(2027, 1, 13, 10, 0, tzinfo=UTC)
PLANNED = datetime(2027, 1, 13, 1, 30, tzinfo=UTC)
PREVIOUS = PLANNED - timedelta(days=1)
ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]

Sessions = async_sessionmaker[AsyncSession]


async def _round(
    sessions: Sessions,
    stacks: list[UUID],
    *,
    name: str = "nightly-example",
    at: str = "02:30",
    enabled: bool = True,
    deleted: bool = False,
    active_since: datetime = datetime(2027, 1, 1, tzinfo=UTC),
) -> UUID:
    async with sessions() as db:
        schedule = Schedule(
            name=name,
            enabled=enabled,
            at_time=at,
            weekdays=ALL_DAYS,
            time_zone="Europe/Rome",
            active_since=active_since,
            created_by="system",
            deleted_at=NOW if deleted else None,
        )
        db.add(schedule)
        await db.flush()
        for position, stack_id in enumerate(stacks):
            db.add(ScheduleItem(schedule_id=schedule.id, stack_id=stack_id, position=position))
        await db.commit()
        return schedule.id


async def _run(
    sessions: Sessions,
    schedule_id: UUID,
    planned_at: datetime,
    status: str,
    *,
    finished_at: datetime | None = None,
    trigger: str = RunTrigger.SCHEDULED.value,
    reason: str | None = None,
) -> UUID:
    async with sessions() as db:
        run = ScheduleRun(
            schedule_id=schedule_id,
            trigger_kind=trigger,
            planned_at=planned_at,
            started_at=None if status == RunStatus.SKIPPED.value else planned_at,
            finished_at=finished_at,
            status=status,
            reason=reason,
            requested_by="system",
            max_parallel_nodes=2,
            count_succeeded=1 if status == RunStatus.SUCCEEDED.value else 0,
        )
        db.add(run)
        await db.commit()
        return run.id


async def _states(sessions: Sessions, now: datetime = NOW) -> dict[str, ov.StackCopyState]:
    async with sessions() as db:
        return {s.name: s for s in await ov.stack_copy_states(db, now)}


async def _doc(sessions: Sessions, hub: Any = None, now: datetime = NOW) -> dict[str, Any]:
    async with sessions() as db:
        return await ov.overview(db, hub or FakeHub(), now)


def _names(items: list[dict[str, Any]]) -> list[str]:
    return [i["name"] for i in items]


@pytest.fixture
async def world(session_factory: Sessions) -> World:
    return await make_world(session_factory, stack_name="app-example")


async def test_recent_copy_rule(world: World) -> None:
    sessions = world.sessions
    recent, _ = await add_stack(world, "recent-example")
    edge, _ = await add_stack(world, "edge-example")
    never, _ = await add_stack(world, "never-example")
    partial, _ = await add_stack(world, "partial-example")
    forgotten, _ = await add_stack(world, "forgotten-example")
    image, _ = await add_stack(world, "image-example")
    manual, _ = await add_stack(world, "manual-example")
    ids = [recent, edge, never, partial, forgotten, image, manual]
    await _round(sessions, ids)
    n = iter(range(1, 100))

    def sid() -> str:
        return hexid(next(n))

    # Newer than the last run minus one hour: recent.
    await add_copy(world, PLANNED - timedelta(minutes=59), data_id=sid(), stack_id=recent)
    # Exactly the last run minus one hour: not newer, so not recent.
    await add_copy(world, PLANNED - timedelta(hours=1), data_id=sid(), stack_id=edge)
    # Only an incomplete copy after the run; the complete one is older.
    await add_copy(world, PREVIOUS, data_id=sid(), stack_id=partial)
    await add_copy(world, PLANNED, data_id=sid(), stack_id=partial, complete=False)
    # A recent copy that retention removed does not count.
    await add_copy(world, PLANNED, data_id=sid(), stack_id=forgotten, status="forgotten")
    # An image copy is not a copy of the stack's data.
    await add_copy(world, PLANNED, data_id=sid(), stack_id=image, kind="image")
    # A manual copy counts like a scheduled one.
    later = PLANNED + timedelta(hours=2)
    await add_copy(world, later, data_id=sid(), stack_id=manual, kind="manual")

    states = await _states(sessions)
    assert states["recent-example"].last_planned_run_at == PLANNED
    doc = await _doc(sessions)
    listed = {i["name"]: i for i in doc["stacks_without_recent_copy"]}
    assert sorted(listed) == [
        "edge-example",
        "forgotten-example",
        "image-example",
        "never-example",
        "partial-example",
    ]
    assert listed["never-example"]["last_complete_copy_at"] is None
    assert listed["partial-example"]["last_complete_copy_at"] == PREVIOUS
    assert listed["edge-example"]["node"] == "node-example"
    assert _names(doc["stacks_unscheduled"]) == ["app-example"]  # make_world's stack
    assert doc["stacks_total"] == 8


async def test_running_round_is_judged_against_the_previous_run(world: World) -> None:
    sessions = world.sessions
    sid = await _round(sessions, [world.stack_id])
    await add_copy(world, PREVIOUS + timedelta(minutes=10), data_id=hexid(1))
    doc = await _doc(sessions)
    assert _names(doc["stacks_without_recent_copy"]) == ["app-example"]
    # Today's run is still running: yesterday's copy is the one expected.
    await _run(sessions, sid, PLANNED, RunStatus.RUNNING.value)
    doc = await _doc(sessions)
    assert doc["stacks_without_recent_copy"] == []


async def test_latest_round_of_a_stack_counts(world: World) -> None:
    sessions = world.sessions
    await _round(sessions, [world.stack_id], name="night-example", at="02:30")
    await _round(sessions, [world.stack_id], name="morning-example", at="09:00")  # 08:00 UTC
    await add_copy(world, PLANNED + timedelta(minutes=5), data_id=hexid(1))
    states = await _states(sessions)
    assert states["app-example"].last_planned_run_at == datetime(2027, 1, 13, 8, 0, tzinfo=UTC)
    assert states["app-example"].without_recent_copy
    # Before the morning run, the night run is the last one.
    early = datetime(2027, 1, 13, 7, 0, tzinfo=UTC)
    assert not (await _states(sessions, early))["app-example"].without_recent_copy


async def test_round_not_run_yet(world: World) -> None:
    """A round enabled after today's time has no planned run yet: an old copy is enough, a
    stack never backed up is listed (conservative: "no copy yet")."""
    sessions = world.sessions
    fresh, _ = await add_stack(world, "fresh-example")
    await _round(sessions, [world.stack_id, fresh], active_since=PLANNED + timedelta(hours=1))
    await add_copy(world, PLANNED - timedelta(days=5), data_id=hexid(1))
    states = await _states(sessions)
    assert states["app-example"].last_planned_run_at is None
    doc = await _doc(sessions)
    assert _names(doc["stacks_without_recent_copy"]) == ["fresh-example"]
    assert doc["stacks_unscheduled"] == []


async def test_unscheduled_missing_and_removed_stacks(world: World) -> None:
    sessions = world.sessions
    in_disabled, _ = await add_stack(world, "disabled-round-example")
    in_deleted, _ = await add_stack(world, "deleted-round-example")
    missing, _ = await add_stack(world, "missing-example")
    removed, _ = await add_stack(world, "removed-example")
    await _round(sessions, [world.stack_id, missing])
    await _round(sessions, [in_disabled, removed], name="off-example", enabled=False)
    await _round(sessions, [in_deleted], name="gone-example", deleted=True)
    async with sessions() as db:
        (await db.get_one(Stack, missing)).status = StackStatus.MISSING.value
        (await db.get_one(Stack, removed)).deleted_at = NOW
        await db.commit()
    doc = await _doc(sessions)
    assert _names(doc["stacks_without_recent_copy"]) == ["app-example"]
    assert _names(doc["stacks_unscheduled"]) == ["deleted-round-example", "disabled-round-example"]
    assert doc["stacks_total"] == 3


async def test_last_round_is_the_newest_finished_or_skipped(world: World) -> None:
    sessions = world.sessions
    assert (await _doc(sessions))["last_round"] is None
    night = await _round(sessions, [world.stack_id])
    other = await _round(sessions, [world.stack_id], name="other-example", at="05:00")
    ended = PREVIOUS + timedelta(minutes=20)
    done = await _run(sessions, night, PREVIOUS, RunStatus.SUCCEEDED.value, finished_at=ended)
    doc = await _doc(sessions)
    assert doc["last_round"]["id"] == done
    assert doc["last_round"]["name"] == "nightly-example"
    assert doc["last_round"]["schedule_id"] == night
    assert doc["last_round"]["succeeded"] == 1
    # A running run is not an outcome.
    await _run(sessions, night, PLANNED, RunStatus.RUNNING.value)
    assert (await _doc(sessions))["last_round"]["id"] == done
    # A run missed while the central was off is recorded at the restart: it is the newest news.
    skipped = await _run(
        sessions,
        other,
        datetime(2027, 1, 13, 4, 0, tzinfo=UTC),
        RunStatus.SKIPPED.value,
        finished_at=datetime(2027, 1, 13, 9, 0, tzinfo=UTC),
        reason="central_off",
    )
    last = (await _doc(sessions))["last_round"]
    assert (last["id"], last["status"], last["reason"]) == (skipped, "skipped", "central_off")


async def test_nodes_destinations_alerts_and_maintenance(world: World) -> None:
    sessions = world.sessions
    seen = NOW - timedelta(minutes=30)
    async with sessions() as db:
        up = Node(name="node-up-example")
        never = Node(name="node-new-example")
        revoked = Node(name="node-revoked-example", status=NodeStatus.REVOKED.value)
        gone = Node(name="node-gone-example", deleted_at=NOW)
        db.add_all([up, never, revoked, gone])
        node = await db.get_one(Node, world.node_id)
        node.last_seen_at = seen
        destination = await db.get_one(Destination, world.destination_id)
        destination.space_used, destination.space_free = 5_000, 15_000
        destination.space_total, destination.space_at = 20_000, NOW
        db.add(Destination(name="s3-example", kind="s3", params={}, enabled=False))
        for i, (severity, status) in enumerate(
            (
                ("critical", AlertStatus.OPEN),
                ("high", AlertStatus.OPEN),
                ("high", AlertStatus.OPEN),
                ("low", AlertStatus.CLOSED),
            )
        ):
            db.add(
                Alert(
                    event="node_unreachable",
                    severity=severity,
                    key=f"overview-example-{i}",
                    status=status.value,
                )
            )
        db.add(
            RepositoryCheckState(
                target=f"repository:{world.repository_id}",
                repository_id=world.repository_id,
                destination_id=world.destination_id,
                last_prune_outcome="failed",
            )
        )
        await db.commit()
        up_id = up.id
    hub = FakeHub()
    hub.up.add(up_id)
    # The channel's last frame is newer than the database copy.
    hub.frames[world.node_id] = seen + timedelta(minutes=1)
    doc = await _doc(sessions, hub)
    assert doc["nodes_total"] == 3
    assert [(n["name"], n["since"]) for n in doc["nodes_unreachable"]] == [
        ("node-example", seen + timedelta(minutes=1)),
        ("node-new-example", None),
    ]
    spaces = [
        (d["name"], d["used_bytes"], d["free_bytes"], d["enabled"]) for d in doc["destinations"]
    ]
    assert spaces == [
        ("local-app-example", 5_000, 15_000, True),
        ("s3-example", None, None, False),
    ]
    assert doc["alerts"] == {
        "open": 3,
        "open_by_severity": {"critical": 1, "high": 2, "medium": 0, "low": 0, "info": 0},
    }
    assert doc["maintenance"] == {
        "to_verify": 0,
        "not_checked_14d": 1,
        "prune_failed": 1,
        "unknown_copies": 0,
    }


# --- API -------------------------------------------------------------------------------------

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def client(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, Any]]:
    caplog.set_level(logging.INFO)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield client, admin


def test_api_every_role_reads_it(client: tuple[TestClient, Any], c: Clock) -> None:
    http, admin = client
    assert http.get("/api/v1/overview").status_code == 200
    runtime = http.app.state.runtime  # type: ignore[attr-defined]

    async def _add() -> None:
        async with runtime.session_factory() as db:
            node = Node(name="node-example")
            db.add(node)
            await db.flush()
            name = "app-example"
            db.add(Stack(node_id=node.id, key=f"compose:{name}", kind="compose", name=name))
            await db.commit()

    assert http.portal is not None
    http.portal.call(_add)
    r = http.post(
        "/api/v1/users",
        json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201, r.text
    with other_client(http, headers={"X-Requested-With": "ferryway"}) as obs:
        assert obs.get("/api/v1/overview").status_code == 401
        enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        r = obs.get("/api/v1/overview")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["last_round"] is None
    assert [n["name"] for n in body["nodes_unreachable"]] == ["node-example"]
    assert body["nodes_unreachable"][0]["since"] is None
    assert [s["name"] for s in body["stacks_unscheduled"]] == ["app-example"]
    assert body["stacks_without_recent_copy"] == []
    assert body["alerts"]["open"] == 0
    assert set(body["maintenance"]) == {
        "to_verify",
        "not_checked_14d",
        "prune_failed",
        "unknown_copies",
    }
