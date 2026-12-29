"""Automatic restore test (phase 3), central side: choice, interval and window, comparison with
the copy's manifest, alerts, tests that did not run, restart and lost outcomes, settings and
rights. Fake agents over the channel; every value is invented."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.db.models import Operation
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_destinations import DataGrant
from ferryway_central.db.models_operations import BackupCopy, ResourceLock
from ferryway_central.db.models_restoretest import RestoreTest
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restoretest.compare import differs, expected_items
from ferryway_central.restoretest.service import Candidate
from tests import migration_fixtures as mf
from tests.agents import EnrolledNode, add_node, send
from tests.helpers import CSRF, Clock, enrol_user, install_clock, other_client, step_up
from tests.restore_fixtures import FakeAgent, add_copy, ok, pump
from tests.stage6 import call, runtime_of
from tests.test_restores import OBSERVER_PASSWORD, Env, env, setup_node  # noqa: F401

TYPES = [*mf.ALL_TYPES, "restore.test"]
GOOD = {"example_pgdata": (3, 200, 0), "/srv/example/app/data": (1, 7, 0)}


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = install_clock(monkeypatch)
    # A Wednesday, far from the maintenance window: nothing starts by itself unless asked.
    clock.now = datetime(2027, 1, 13, 12, 0, 1, tzinfo=UTC)
    return clock


def restored(op: pb.Operation, counts: dict[str, tuple[int, int, int]]) -> pb.OperationResult:
    items = [
        pb.RestoreTestItemResult(
            kind=i.kind,
            source=i.source,
            done=True,
            regular_files=counts[i.source][0],
            regular_file_bytes=counts[i.source][1],
            dirs=counts[i.source][2],
        )
        for i in op.restore_test.items
    ]
    return ok(op, restore_test=pb.RestoreTestResult(failure=pb.RESTORE_FAILURE_NONE, items=items))


@contextmanager
def ready(env: Env, types: list[str] | None = None) -> Iterator[tuple[FakeAgent, EnrolledNode]]:  # noqa: F811
    node = add_node(env.client, env.agent, env.c, env.admin)
    with mf.session(env.agent, node, types or TYPES) as ws:
        setup_node(env, ws)
        agent = FakeAgent(ws)
        agent.answers["restore.test"] = lambda op: restored(op, GOOD)
        yield agent, node


def start(env: Env) -> Any:  # noqa: F811
    return env.client.post(f"/api/v1/stacks/{env.stack_id()}/restore-test")


def listed(env: Env) -> list[dict[str, Any]]:  # noqa: F811
    r = env.client.get(f"/api/v1/stacks/{env.stack_id()}/restore-tests")
    assert r.status_code == 200, r.text
    found: list[dict[str, Any]] = r.json()
    return found


def history(env: Env) -> list[RestoreTest]:  # noqa: F811
    """Newest first, from the database: a jump of the clock ends the browser's session."""
    return env.rows(select(RestoreTest).order_by(RestoreTest.id.desc()))


def finish(env: Env, agent: FakeAgent) -> RestoreTest:  # noqa: F811
    pump([agent], lambda: history(env)[0].outcome != "open")
    return history(env)[0]


def open_alerts(env: Env) -> list[Alert]:  # noqa: F811
    return [
        a
        for a in env.rows(select(Alert).where(Alert.event == "restore_test_failed"))
        if a.status == "open"
    ]


def sweep(env: Env, at: datetime | None = None) -> None:  # noqa: F811
    service = runtime_of(env.client).restore_tests
    assert service is not None
    call(env.client, service.sweep, at or env.c.now)


WINDOW = datetime(2027, 1, 17, 4, 0, tzinfo=UTC)
"""Sunday 05:00 in the time zone the setup of the tests chose (Europe/Rome)."""


# --- comparison ---------------------------------------------------------------------------------


def _item(kind: str, name: str, files: int, size: int, dirs: int = 0, links: int = 0) -> Any:
    return {
        "kind": kind,
        "name": name,
        "regular_files": files,
        "regular_file_bytes": size,
        "dirs": dirs,
        "symlinks": links,
        "other_nodes": 0,
    }


def _got(source: str, files: int, size: int, dirs: int = 0, links: int = 0) -> Any:
    return {**_item("", "", files, size, dirs, links), "source": source, "done": True}


def test_nested_binds_are_restored_once_and_added_up() -> None:
    items = expected_items(
        {
            "items": [
                _item("volume", "example_data", 2, 20, 1, 1),
                _item("bind", "/srv/a", 1, 5),
                _item("bind", "/srv/a/inner", 4, 40, 2),
                _item("bind", "/srv/a/one.conf", 1, 3),
                _item("bind", "/srv/ab", 1, 1),
                {"kind": "network_volume", "name": "nfs", "recreate_only": True},
            ]
        }
    )
    assert [i.source for i in items] == ["example_data", "/srv/a", "/srv/ab"]
    # /srv/a/inner is one more folder; /srv/a/one.conf may be a file or a folder with one file.
    good = [_got("example_data", 2, 20, 1, 1), _got("/srv/a", 6, 48, 3), _got("/srv/ab", 1, 1)]
    assert differs(items, good) is None
    assert differs(items, [good[0], _got("/srv/a", 6, 48, 4), good[2]]) is None
    assert differs(items, [good[0], _got("/srv/a", 6, 48, 2), good[2]]) == "bind:/srv/a"
    assert differs(items, [good[0], _got("/srv/a", 6, 47, 3), good[2]]) == "bind:/srv/a"
    assert differs(items, good[:2]) == "bind:/srv/ab"
    assert differs(items, [{**good[0], "done": False}, *good[1:]]) == "volume:example_data"


# --- one test -----------------------------------------------------------------------------------


def test_a_good_copy_passes(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, node):
        copy_id = add_copy(env.client)
        r = start(env)
        assert r.status_code == 202, r.text
        assert start(env).json()["code"] == "test_open"
        assert call(
            env.client,
            _in_use,
            env,
            copy_id,
        )
        test = finish(env, agent)
        assert (test.outcome, test.reason) == ("passed", None)
        assert (test.files, test.bytes, str(test.node_id)) == (4, 207, node.node_id)
        assert test.copy_id == copy_id and test.started_at and test.finished_at
        assert not call(env.client, _in_use, env, copy_id)
        sent = agent.of_type("restore.test")
        assert len(sent) == 1
        params = sent[0].restore_test
        assert params.repository.password and params.repository.url.startswith("rest:https://")
        assert [(i.source, i.expected_bytes) for i in params.items] == [
            ("example_pgdata", 200),
            ("/srv/example/app/data", 7),
        ]
        assert not agent.of_type("stack.stop")  # the stack is left alone
        assert {g.mode for g in env.rows(select(DataGrant))} == {"read"}
        assert not env.rows(select(ResourceLock))
        assert not open_alerts(env)


async def _in_use(env: Env, copy_id: UUID) -> bool:  # noqa: F811
    runtime = runtime_of(env.client)
    async with runtime.session_factory() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        return copy_id in await runtime.copies_in_use.open_copies(db, copy.repository_id)


def test_missing_files_fail_with_an_alert_that_the_next_good_test_closes(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        one_missing = {**GOOD, "example_pgdata": (2, 200, 0)}
        agent.answers["restore.test"] = lambda op: restored(op, one_missing)
        assert start(env).status_code == 202
        test = finish(env, agent)
        assert (test.outcome, test.reason) == ("failed", "different")
        done = select(Operation.status).where(Operation.type == "restore.test")
        assert env.rows(done) == ["failed"]  # also in Activity
        (alert,) = open_alerts(env)
        assert alert.severity == "critical"
        agent.answers["restore.test"] = lambda op: restored(op, GOOD)
        assert start(env).status_code == 202
        assert finish(env, agent).outcome == "passed"
        assert not open_alerts(env)


def test_a_damaged_repository_fails_with_the_agents_reason(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        agent.answers["restore.test"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_test=pb.RestoreTestResult(failure=pb.RESTORE_FAILURE_RESTIC),
        )
        assert start(env).status_code == 202
        test = finish(env, agent)
        assert (test.outcome, test.reason) == ("failed", "restic")
        assert len(open_alerts(env)) == 1


def test_a_test_that_did_not_run_is_not_a_failure(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        agent.reject.add("restore.test")
        assert start(env).status_code == 202
        test = finish(env, agent)
        assert (test.outcome, test.reason) == ("not_run", "not_started")
        agent.reject.clear()
        agent.answers["restore.test"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            detail="interrupted: the agent restarted during the operation",
        )
        assert start(env).status_code == 202
        test = finish(env, agent)
        assert (test.outcome, test.reason) == ("not_run", "agent_restarted")
        assert not open_alerts(env)


def test_cancel(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        agent.answers["restore.test"] = lambda op: None
        op_id = start(env).json()["operation_id"]
        pump([agent], lambda: bool(agent.of_type("restore.test")))
        assert env.client.post(f"/api/v1/operations/{op_id}/cancel").status_code == 200
        pump([agent], lambda: op_id in agent.cancels)
        result = pb.OperationResult(operation_id=op_id, outcome=pb.OPERATION_OUTCOME_CANCELLED)
        send(agent.ws, pb.Frame(operation_result=result))
        assert finish(env, agent).outcome == "cancelled"
        assert not open_alerts(env)


# --- what can be tested -------------------------------------------------------------------------


def test_refusals_say_why(env: Env) -> None:  # noqa: F811
    with ready(env, mf.ALL_TYPES) as (_agent, _node):
        assert start(env).json()["code"] == "no_testable_copy"
        add_copy(env.client)
        assert start(env).json()["code"] == "agent_outdated"
        assert env.client.get("/api/v1/settings/restore-test").json()["blocked"] == "agent_outdated"
    # The session is closed: the node is away.
    pump([], lambda: start(env).json().get("code") == "node_not_connected")
    assert not env.rows(select(RestoreTest))


def test_a_definition_only_copy_is_not_tested(env: Env) -> None:  # noqa: F811
    with ready(env):
        add_copy(env.client, definition_only=True)
        assert start(env).json()["code"] == "no_testable_copy"


def test_the_test_node_runs_the_test(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, node):
        add_copy(env.client)
        other = add_node(env.client, env.agent, env.c, env.admin, name="node-test")
        with mf.session(env.agent, other, TYPES) as ws:
            second = FakeAgent(ws)
            second.answers = agent.answers
            body = {"enabled": True, "interval_days": 30, "node_id": other.node_id}
            r = env.client.put("/api/v1/settings/restore-test", json=body)
            assert r.status_code == 200, r.text
            pump([agent, second], lambda: start(env).status_code == 202)
            pump([agent, second], lambda: history(env)[0].outcome == "passed")
            assert second.of_type("restore.test") and not agent.of_type("restore.test")
            assert listed(env)[0]["node_name"] == "node-test" and node.node_id != other.node_id


def test_the_stack_tested_longest_ago_comes_first(env: Env) -> None:  # noqa: F811
    with ready(env):
        add_copy(env.client)
        add_copy(env.client, "container:tool-example", UUID("0193b8a0-0000-7000-8000-0000000000c9"))
        ids = {k: UUID(env.stack_id(k)) for k in ("compose:example", "container:tool-example")}
        service = runtime_of(env.client).restore_tests
        assert service is not None

        async def pick(tested: dict[str, int]) -> str:
            async with runtime_of(env.client).session_factory() as db:
                for key, days in tested.items():
                    db.add(
                        RestoreTest(
                            stack_id=ids[key],
                            copy_time=env.c.now,
                            node_id=UUID(int=1),
                            requested_by="system",
                            outcome="passed",
                            created_at=env.c.now - timedelta(days=days),
                        )
                    )
                await db.flush()
                found = await service.choose(db)
                assert isinstance(found, Candidate)
                key = found.stack.key
                await db.rollback()
                return key

        assert {call(env.client, pick, {}) for _ in range(40)} == set(ids)  # at random
        assert call(env.client, pick, {"compose:example": 90}) == "container:tool-example"
        both = {"compose:example": 90, "container:tool-example": 40}
        assert call(env.client, pick, both) == "compose:example"


# --- by itself ----------------------------------------------------------------------------------


def test_starts_by_itself_in_the_window_once_per_interval(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        env.c.now = WINDOW - timedelta(minutes=1)
        sweep(env)
        assert not history(env)
        first = env.c.now = WINDOW + timedelta(hours=1)
        sweep(env)
        pump([agent], lambda: bool(history(env)) and history(env)[0].outcome == "passed")
        assert history(env)[0].requested_by == "system"
        for week in range(1, 5):  # 28 days: not yet
            env.c.now = first + timedelta(weeks=week)
            sweep(env)
        assert len(history(env)) == 1
        assert call(env.client, _next_at, env) == WINDOW + timedelta(weeks=5)


async def _next_at(env: Env) -> datetime | None:  # noqa: F811
    runtime = runtime_of(env.client)
    assert runtime.restore_tests is not None
    async with runtime.session_factory() as db:
        return await runtime.restore_tests.next_at(db, env.c.now)


def test_not_run_is_tried_again_in_the_same_window(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        agent.reject.add("restore.test")
        env.c.now = WINDOW + timedelta(hours=1)
        sweep(env)
        pump([agent], lambda: bool(history(env)) and history(env)[0].outcome == "not_run")
        agent.reject.clear()
        sweep(env)
        assert len(history(env)) == 1  # a pause first
        env.c.advance(minutes=16)
        sweep(env)
        pump([agent], lambda: history(env)[0].outcome == "passed")
        assert len(history(env)) == 2


def test_switched_off(env: Env) -> None:  # noqa: F811
    with ready(env):
        add_copy(env.client)
        body = {"enabled": False, "interval_days": 30, "node_id": None}
        r = env.client.put("/api/v1/settings/restore-test", json=body)
        assert r.status_code == 200 and r.json()["next_at"] is None
        env.c.now = WINDOW + timedelta(hours=1)
        sweep(env)
        assert not env.rows(select(RestoreTest))


# --- lost outcomes ------------------------------------------------------------------------------


def test_a_lost_outcome_ends_and_gives_the_node_back(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        agent.answers["restore.test"] = lambda op: None
        assert start(env).status_code == 202
        pump([agent], lambda: bool(history(env)[0].started_at))
    status = select(Operation.status).where(Operation.type == "restore.test")
    pump([], lambda: env.rows(status) == ["unknown"])
    sweep(env)
    assert history(env)[0].outcome == "open"
    env.c.advance(hours=26)
    sweep(env)
    test = history(env)[0]
    assert (test.outcome, test.reason) == ("not_run", "outcome_lost")
    assert not env.rows(select(ResourceLock)) and not open_alerts(env)


def test_an_outcome_stored_before_a_stop_is_settled_later(env: Env) -> None:  # noqa: F811
    """The central stopped between the operation's end and the test's."""
    with ready(env) as (agent, _node):
        add_copy(env.client)
        service = runtime_of(env.client).restore_tests
        assert service is not None
        settle = service.child_final
        service.child_final = lambda *a: None  # type: ignore[method-assign]
        assert start(env).status_code == 202
        done = select(Operation.status).where(Operation.type == "restore.test")
        pump([agent], lambda: env.rows(done) == ["succeeded"])
        assert history(env)[0].outcome == "open"
        service.child_final = settle  # type: ignore[method-assign]
        sweep(env)
        assert history(env)[0].outcome == "passed"


# --- settings and rights ------------------------------------------------------------------------


def test_settings_are_checked(env: Env) -> None:  # noqa: F811
    url = "/api/v1/settings/restore-test"
    assert env.client.get(url).json() == {
        "enabled": True,
        "interval_days": 30,
        "node_id": None,
        "next_at": "2027-01-17T04:00:00Z",
        "blocked": "no_stack",
    }
    for days in (6, 366):
        r = env.client.put(url, json={"enabled": True, "interval_days": days})
        assert r.status_code == 422
    r = env.client.put(url, json={"enabled": True, "interval_days": 7, "node_id": str(UUID(int=5))})
    assert (r.status_code, r.json()["code"]) == (422, "node_unknown")


def test_an_observer_reads_only(env: Env) -> None:  # noqa: F811
    user = {"username": "observer-example", "password": OBSERVER_PASSWORD, "role": "observer"}
    step = step_up(env.c, env.admin.secret)
    assert env.client.post("/api/v1/users", json=user, headers=step).status_code == 201
    with ready(env), other_client(env.client, headers=dict(CSRF)) as browser:
        enrol_user(browser, env.c, "observer-example", OBSERVER_PASSWORD)
        assert browser.get("/api/v1/settings/restore-test").status_code == 200
        assert browser.get(f"/api/v1/stacks/{env.stack_id()}/restore-tests").json() == []
        body = {"enabled": False, "interval_days": 30}
        assert browser.put("/api/v1/settings/restore-test", json=body).status_code == 403
        assert browser.post(f"/api/v1/stacks/{env.stack_id()}/restore-test").status_code == 403


def _change(env: Env, status: str) -> None:  # noqa: F811
    async def put() -> None:
        async with runtime_of(env.client).session_factory() as db:
            op = await db.scalar(select(Operation).where(Operation.type == "destination.change"))
            if op is None:
                op = Operation(
                    type="destination.change",
                    stack_id=UUID(env.stack_id()),
                    requested_by="test",
                    deadline_at=env.c.now + timedelta(days=1),
                )
                db.add(op)
            op.status = status
            await db.commit()

    call(env.client, put)


def test_no_test_while_the_copies_move_to_another_destination(env: Env) -> None:  # noqa: F811
    with ready(env) as (agent, _node):
        add_copy(env.client)
        _change(env, "running")
        r = start(env)
        assert (r.status_code, r.json()["code"]) == (409, "destination_change_running")
        assert env.client.get("/api/v1/settings/restore-test").json()["blocked"] == (
            "destination_change_running"
        )
        _change(env, "succeeded")
        assert start(env).status_code == 202
        assert finish(env, agent).outcome == "passed"


def test_a_copy_moved_before_its_test_ran_is_no_failure(env: Env) -> None:  # noqa: F811
    async def move() -> None:
        async with runtime_of(env.client).session_factory() as db:
            for copy in await db.scalars(select(BackupCopy)):
                copy.data_snapshot_id = "9" * 64
            await db.commit()

    with ready(env) as (agent, _node):
        add_copy(env.client)
        agent.answers["restore.test"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_test=pb.RestoreTestResult(failure=pb.RESTORE_FAILURE_RESTIC),
        )
        assert start(env).status_code == 202
        call(env.client, move)
        test = finish(env, agent)
        assert (test.outcome, test.reason) == ("not_run", "copy_gone")
        assert not open_alerts(env)
