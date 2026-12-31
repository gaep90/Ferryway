# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""Route ``portainer_move`` (docs/dev/phase2-portainer-design.md, 1.6): Portainer moves its own
stack to another of its environments. ``World`` fails a test in which the stack runs on two nodes
at any moment, a record is associated while a start of Portainer runs, or a call names an
environment that is not the record's. Every value is invented."""

import threading
from contextlib import ExitStack
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.db.models import Stack
from ferryway_central.migration import move, routes
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests.fake_portainer import WEBHOOK, CreatingPortainer, stack_record
from tests.migration_fixtures import source_check
from tests.migration_seed import go_on as seeded_go_on
from tests.migration_seed import lose, seed_running
from tests.moving_fixtures import STACK, World
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    c,
    env,
    plan,
    pump,
    switched,
)
from tests.test_migration_return import go_back
from tests.test_migration_routes import (
    confirmed,
    in_portainer,
    leave_portainer,
    rows,
    second_instance,
    target,
)
from tests.test_migration_safety import (  # noqa: F401
    _deploy_wait,
    _not_healthy_check,
    _start_origin,
    portainer,
)
from tests.test_portainer_updates import suspended

LINES = pytest.mark.parametrize("version", ["2.39.9", "2.45.5"])


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(move, "READ_PAUSE", 0.1)
    monkeypatch.setattr(move, "BACK_PAUSE", 0.1)


def moving(env: Env, w: World, step: str = "recreate", **values: Any) -> str:
    """The switch at ``step`` on this route, the old stack stopped from ``recreate`` on. The
    service's own sweep leaves it alone until :func:`go_on`."""
    migrations = runtime_of(env.client).migrations
    assert migrations is not None

    async def held(_mid: UUID) -> bool:
        return False

    migrations._advance_once = held  # type: ignore[method-assign]
    mid = seed_running(env, w.n, step, **w.seeded(recreate_route=move.ROUTE, **values))
    if step == "recreate":
        suspended(env, w, mid)
        w.stopped(1)
    return mid


def go_on(env: Env, mid: str) -> None:
    del runtime_of(env.client).migrations._advance_once  # type: ignore[union-attr]
    seeded_go_on(env, mid)


def ends(env: Env, w: World, mid: str, *wanted: str) -> dict[str, Any]:
    pump(w.n.agents, lambda: env.state(mid) in wanted, 40)
    return env.get(mid)


def put_back(env: Env, w: World, mid: str, where: int) -> None:
    """Portainer has the stack as it was, active, on environment ``where``."""
    pump(w.n.agents, lambda: w.row(mid).updates_state == "restored", 40)
    record = w.record
    assert (record["EndpointId"], record["Status"]) == (where, 1)
    assert w.runs_on == {where}
    if record["GitConfig"]:
        assert record["AutoUpdate"]["Webhook"] == WEBHOOK
        assert record["ResourceControl"]["UserAccesses"] == [{"UserId": 2}]


# --- the whole way -------------------------------------------------------------------------------


@LINES
@pytest.mark.parametrize("git", [True, False])
def test_the_stack_moves_with_all_it_has(env: Env, version: str, git: bool) -> None:
    with ExitStack() as stack:
        w = World(env, stack, version=version, git=git, **({"interval": "5m"} if git else {}))
        w.p.source_interval = "5m" if git and w.p.new_line else None
        w.read_definition()
        found = target(env, w.n)
        assert found["eligible"] and found["route"] == "portainer_move"
        mid = switched(env, w.n)
        body = env.get(mid)
        assert body["state"] == "pending_confirmation", body
        assert body["route"] == "portainer_move" and rows(env, mid)["recreate.portainer_move"]
        assert "recreate.portainer_new_stack" not in rows(env, mid)
        if git:
            told = rows(env, mid)["recreate.updates_suspended"]
            assert told["level"] == "green"
            assert told["params"]["items"] == ["webhook", "updates"]
        assert w.runs_on == {2} and w.record["EndpointId"] == 2
        assert w.log == ["stack.stop@1", "portainer@2"] or w.log[-1] == "stack.start@2", w.log
        # Until the confirmation neither a push nor the polling touches it.
        w.p.poll()
        assert w.p.webhook() == 404
        row = env.rows(select(Stack).where(Stack.key == "compose:example"))[0]
        assert (row.portainer_stack_id, row.kind) == (STACK, "portainer")
        assert str(row.node_id) == w.n.nb.node_id
        confirmed(env, w.n, mid)
        put_back(env, w, mid, 2)
        assert w.p.deleted == [] and w.p.created == []
        assert env.get(mid)["updates"] == (
            {"state": "restored", "kinds": ["webhook", "polling"]} if git else None
        )
        if git:
            assert w.p.webhook() == 204 and w.runs_on == {2}


def test_the_agent_is_not_asked_about_a_stack_portainer_moves(env: Env) -> None:
    """It recreates nothing: what it would refuse must not block the move."""
    with ExitStack() as stack:
        w = World(env, stack)
        assert target(env, w.n)["route"] == "portainer_move"
        plan(env, w.n)
        assert not w.n.b.of_type("restore.stack.check")


def test_the_match_is_not_judged_while_the_record_is_elsewhere(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.start = "late"
        mid = moving(env, w)
        go_on(env, mid)
        pump(w.n.agents, lambda: w.p.pending is not None, 20)
        runtime = runtime_of(env.client)
        assert runtime.portainer is not None
        sync, sid = runtime.portainer, UUID(env.stack_id())
        assert w.record["EndpointId"] == 2
        call(env.client, lambda: sync.match_stack(sid))
        row = env.rows(select(Stack).where(Stack.key == "compose:example"))[0]
        assert (row.portainer_stack_id, row.kind) == (STACK, "portainer")
        w.p.end_start()
        ends(env, w, mid, "pending_confirmation")


def test_another_portainer_version_gets_a_new_stack(
    env: Env,
    portainer: CreatingPortainer,
) -> None:
    from sqlalchemy import update

    from ferryway_central.db.models import PortainerInstance
    from tests.test_migration_routes import change

    portainer.fake.stacks = [stack_record(5, "example", 1)]
    with ExitStack() as stack:
        n = Nodes(env, stack)
        in_portainer(env)
        change(env, update(PortainerInstance).values(version="2.40.0"))
        assert target(env, n)["route"] == "portainer"


# --- the start fails, or says nothing ------------------------------------------------------------


@LINES
@pytest.mark.parametrize("fault", ["fail", "denied", "conflict", "unhealthy"])
def test_a_start_that_fails_goes_back(env: Env, version: str, fault: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack, version=version)
        mid = moving(env, w, "updates")
        if fault == "fail":
            w.p.start = "fail"
        elif fault == "denied":
            w.p.start = "denied"
        elif fault == "conflict":
            w.p.start = "conflict"
        else:
            w.n.b.answers["stack.start"] = _not_healthy_check
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back", "rollback_failed")
        assert body["state"] == "rolled_back", body
        named = {"unhealthy": "not_healthy", "denied": "portainer_no_image"}
        assert body["failure_reason"] == named.get(fault, "recreate_failed")
        put_back(env, w, mid, 1)
        assert w.p.deleted == []
        assert bool(w.n.b.of_type("stack.stop")) == (fault != "conflict")


@LINES
@pytest.mark.parametrize("answer", ["late", "proxy"])
def test_a_start_without_an_answer_is_waited_for(env: Env, version: str, answer: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack, version=version)
        w.p.start = answer
        mid = moving(env, w)
        go_on(env, mid)
        pump(w.n.agents, lambda: w.p.pending is not None, 20)
        assert env.state(mid) == "switching"
        w.p.end_start()
        ends(env, w, mid, "pending_confirmation")
        assert w.p.names().count("start") == 1


@LINES
def test_a_start_that_never_ends_blocks_and_the_record_stays(
    env: Env, version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A4: associated back during the start, its end would write the new environment again and
    run the stack there, next to the old one."""
    _deploy_wait(monkeypatch, 1.0)
    with ExitStack() as stack:
        w = World(env, stack, version=version)
        w.p.start = "late"
        mid = moving(env, w)
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back", "rollback_failed")
        assert body["state"] == "rollback_failed", body
        assert body["failure_reason"] == "portainer_deploy_unknown"
        assert ("not_restarted", "portainer_deploy_unknown") in env.alerts.events
        assert w.record["EndpointId"] == 2 and not w.n.a.of_type("stack.start")
        _deploy_wait(monkeypatch, 3600.0)
        r = _start_origin(env, w.n, mid)
        assert r.status_code == 409 and r.json()["code"] == "portainer_deploying", r.text
        # It ends after all, and runs on the new node: the old one is still refused.
        w.p.end_start()
        r = _start_origin(env, w.n, mid)
        assert r.status_code == 409 and r.json()["code"] == "arrival_running", r.text
        assert w.runs_on == {2}


def test_start_on_the_old_node_after_the_time_a_start_can_take(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deploy_wait(monkeypatch, 1.0)
    with ExitStack() as stack:
        w = World(env, stack, version="2.39.9")
        w.p.start = "late"
        mid = moving(env, w)
        go_on(env, mid)
        ends(env, w, mid, "rollback_failed")
        w.p.end_start(ok=False)  # 2.39 leaves no trace of it
        assert w.record["Status"] == 2
        env.c.advance(seconds=2)
        r = _start_origin(env, w.n, mid)
        assert r.status_code == 202, r.text
        ends(env, w, mid, "rolled_back")
        put_back(env, w, mid, 1)


# --- Portainer stops answering -------------------------------------------------------------------


def later(env: Env, w: World, mid: str) -> None:
    r = env.client.post(f"/api/v1/migrations/{mid}/portainer-retry")
    assert r.status_code == 202, r.text


def waits(env: Env, w: World, mid: str) -> None:
    pump(w.n.agents, lambda: w.row(mid).phase == "waiting_portainer", 20)


@pytest.mark.parametrize("fault", ["down", "associate", "start"])
def test_a_silent_portainer_is_asked_again(env: Env, fault: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moving(env, w)
        w.p.fake.down = fault == "down"
        w.p.associate_lost = fault == "associate"
        w.p.start = "refused" if fault == "start" else "ok"
        go_on(env, mid)
        waits(env, w, mid)
        assert w.runs_on == set() and env.get(mid)["can"]["cancel"]
        w.p.fake.down, w.p.start = False, "ok"
        later(env, w, mid)
        ends(env, w, mid, "pending_confirmation")
        assert w.runs_on == {2}


@pytest.mark.parametrize("status", [404, 502, 503, 504])
def test_a_proxy_that_answers_for_portainer_is_silence_too(env: Env, status: int) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moving(env, w)
        w.proxied(status)
        go_on(env, mid)
        waits(env, w, mid)
        assert w.runs_on == set() and env.get(mid)["can"]["cancel"]
        w.direct()
        later(env, w, mid)
        ends(env, w, mid, "pending_confirmation")
        assert w.runs_on == {2}


@pytest.mark.parametrize("fault", ["down", "associate", "start"])
def test_cancelled_while_portainer_is_silent(env: Env, fault: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moving(env, w)
        w.p.fake.down = fault == "down"
        w.p.associate_lost = fault == "associate"
        w.p.start = "refused" if fault == "start" else "ok"
        go_on(env, mid)
        waits(env, w, mid)
        w.p.fake.down = False
        r = env.client.post(f"/api/v1/migrations/{mid}/cancel", json={})
        assert r.status_code in (200, 202, 204), r.text
        ends(env, w, mid, "rolled_back")
        put_back(env, w, mid, 1)


def test_a_record_that_cannot_go_back_blocks_the_old_node(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.start = "fail"
        mid = moving(env, w)
        remove = w.n.b.answers["stack.remove"]

        def removed(op: pb.Operation) -> Any:
            w.p.fake.down = True
            return remove(op)

        w.n.b.answers["stack.remove"] = removed
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back", "rollback_failed")
        assert (body["state"], body["blocked_by"]) == ("rollback_failed", "portainer_stack_left")
        assert ("not_restarted", "rollback_blocked") in env.alerts.events
        assert not w.n.a.of_type("stack.start") and w.runs_on == set()
        w.p.fake.down = False
        r = _start_origin(env, w.n, mid)
        assert r.status_code == 202, r.text
        ends(env, w, mid, "rolled_back")
        put_back(env, w, mid, 1)


@pytest.mark.parametrize("answers", [None, 2])
@pytest.mark.parametrize("status", [404, 502])
def test_a_proxys_answer_in_the_rollback_does_not_start_the_old_node(
    env: Env, status: int, answers: int | None
) -> None:
    """The record is still on the new environment: the old node waits for Portainer itself."""
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.start = "fail"
        mid = moving(env, w)
        remove = w.n.b.answers["stack.remove"]

        def removed(op: pb.Operation) -> Any:
            w.proxied(status, answers)
            return remove(op)

        w.n.b.answers["stack.remove"] = removed
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back", "rollback_failed")
        if answers is None:
            assert (body["state"], body["blocked_by"]) == (
                "rollback_failed",
                "portainer_stack_left",
            )
            assert not w.n.a.of_type("stack.start") and w.record["EndpointId"] == 2
            w.direct()
            assert _start_origin(env, w.n, mid).status_code == 202
            body = ends(env, w, mid, "rolled_back")
        assert body["state"] == "rolled_back", body
        put_back(env, w, mid, 1)


def test_start_on_the_old_node_does_not_wait_for_a_backup_of_portainer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backup keeps Portainer to itself for as long as its archive takes; the stack is down."""
    monkeypatch.setattr(move, "BACK_WITHIN", 0.5, raising=False)
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.start = "fail"
        mid = moving(env, w)
        remove = w.n.b.answers["stack.remove"]

        def removed(op: pb.Operation) -> Any:
            w.p.fake.down = True
            return remove(op)

        w.n.b.answers["stack.remove"] = removed
        go_on(env, mid)
        ends(env, w, mid, "rollback_failed")
        w.p.fake.down = False
        portainer = runtime_of(env.client).portainer
        assert portainer is not None
        lock = portainer.write_lock(w.instance)
        call(env.client, lock.acquire)

        async def release() -> None:
            lock.release()

        released = []
        timer = threading.Timer(8, lambda: released.append(call(env.client, release)))
        timer.start()
        try:
            r = _start_origin(env, w.n, mid)
            assert r.status_code == 202, r.text
            assert not released, "the start waited for the backup"
        finally:
            timer.join()
        ends(env, w, mid, "rolled_back")
        put_back(env, w, mid, 1)


# --- a restart of the central --------------------------------------------------------------------


@LINES
@pytest.mark.parametrize("point", ["begun", "associated", "started", "running"])
def test_a_restart_goes_back_from_every_point(
    env: Env, version: str, point: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ferryway_central.clock import utcnow

    with ExitStack() as stack:
        w = World(env, stack, version=version)
        sent = point in ("started", "running")
        mid = moving(
            env,
            w,
            bag={
                "move": {"begun": True, "old": 1, "new": 2},
                "arrival_touched": sent,
            },
            portainer_create_sent_at=utcnow() if sent else None,
        )
        if point != "begun":
            w.record["EndpointId"], w.record["Status"] = 2, 2
        if point == "started":
            w.p.pending = {"Id": STACK, "EndpointId": 2}
        if point == "running":
            w.record["Status"] = 1
            w.started(2)
        migrations = runtime_of(env.client).migrations
        assert migrations is not None
        call(env.client, migrations.recover)
        go_on(env, mid)
        if point == "started":
            pump(w.n.agents, lambda: env.state(mid) == "rolling_back", 20)
            w.p.end_start()  # Portainer went on while the central was away
        body = ends(env, w, mid, "rolled_back", "rollback_failed")
        assert body["state"] == "rolled_back", body
        assert body["failure_reason"] == "central_restarted"
        put_back(env, w, mid, 1)


# --- somebody else in Portainer ------------------------------------------------------------------


@pytest.mark.parametrize("change", ["environment", "name", "gone"])
def test_a_stack_changed_in_portainer_is_left_alone(env: Env, change: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.fake.endpoints.append({**w.p.fake.endpoints[0], "Id": 3, "Name": "node-example-c"})
        mid = moving(env, w)
        before = len(w.p.calls)
        if change == "environment":
            w.record["EndpointId"] = 3
        elif change == "name":
            w.record["Name"] = "another"
        else:
            w.p.fake.stacks = []
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back")
        assert body["failure_reason"] == "portainer_stack_changed"
        assert w.p.calls[before:] == [] and w.runs_on == {1}


def test_a_stack_of_that_name_on_the_new_environment_is_not_joined(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.fake.stacks.append(stack_record(9, "example", 2))
        mid = moving(env, w)
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back")
        assert body["failure_reason"] == "recreate_failed"
        assert "start" not in w.p.names() and w.runs_on == {1}
        assert not [v for what, v in w.p.calls if what == "associate" and v["to"] == 2]
        put_back(env, w, mid, 1)


def test_an_old_stack_started_meanwhile_is_not_moved(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moving(env, w)
        w.started(1)
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back")
        assert body["failure_reason"] == "old_stack_running"
        assert "start" not in w.p.names() and w.runs_on == {1}


# --- back to the old node ------------------------------------------------------------------------


def moved(env: Env, w: World) -> str:
    """Moved and running on the new node, not confirmed."""
    mid = moving(env, w)
    go_on(env, mid)
    ends(env, w, mid, "pending_confirmation")
    pump(w.n.agents, lambda: not any(s["state"] == "running" for s in env.get(mid)["steps"]), 20)
    return mid


@LINES
def test_back_to_the_old_node(env: Env, version: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack, version=version, interval="5m")
        w.p.source_interval = "5m" if w.p.new_line else None
        mid = moved(env, w)
        go_back(env, mid)
        ends(env, w, mid, "returned")
        put_back(env, w, mid, 1)
        assert w.p.deleted == [] and w.p.webhook() == 204


def test_a_return_with_portainer_away_stops_nothing(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moved(env, w)
        w.p.fake.down = True
        go_back(env, mid)
        pump(
            w.n.agents,
            lambda: env.get(mid)["failure_reason"] == "portainer_unavailable",
            20,
        )
        assert env.state(mid) == "pending_confirmation" and w.runs_on == {2}
        assert not w.n.b.of_type("stack.stop")


@pytest.mark.parametrize("fault", ["down", "lost"])
def test_a_return_undone_ends_on_the_new_environment(env: Env, fault: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moved(env, w)
        write = w.n.a.answers.get("restore.data")

        def restored(op: pb.Operation) -> Any:
            from tests.restore_fixtures import default_answer

            if fault == "down":
                w.p.fake.down = True
            else:
                w.p.associate_status = 500
            return (write or default_answer)(op)

        w.n.a.answers["restore.data"] = restored
        go_back(env, mid)
        pump(w.n.agents, lambda: env.get(mid)["failure_step"] == "switch_back", 40)
        ends(env, w, mid, "pending_confirmation")
        assert w.runs_on == {2} and not w.n.a.of_type("stack.start")
        w.p.fake.down, w.p.associate_status = False, 200
        confirmed(env, w.n, mid)
        put_back(env, w, mid, 2)


# --- the wait of a rollback ----------------------------------------------------------------------


def test_a_rollback_decided_while_waiting_leaves_the_wait(
    env: Env, portainer: CreatingPortainer
) -> None:
    """Route ``portainer`` too: the wait was taken up again instead of the rollback."""
    portainer.fake.down = True
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed_running(env, n, "recreate", recreate_route="portainer")
        seeded_go_on(env, mid)
        pump(n.agents, lambda: _phase(env, mid) == "waiting_portainer", 20)
        portainer.fake.stacks = [stack_record(9, "example", 2)]
        portainer.fake.down = False
        r = env.client.post(f"/api/v1/migrations/{mid}/portainer-retry")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 20)


def _phase(env: Env, mid: str) -> str | None:
    from ferryway_central.db.models_migration import StackMigration

    found: str | None = env.rows(
        select(StackMigration.phase).where(StackMigration.id == UUID(mid))
    )[0]
    return found


def test_back_from_a_lost_node_portainer_does_not_know_any_more(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record goes back even when the new node is not linked to its environment now."""
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moved(env, w)
        w.stopped(2)
        lose(env, monkeypatch, w.n.nb.node_id)
        leave_portainer(env, w.n.nb)
        r = go_back(env, mid, arrival_lost=True)
        assert r.status_code == 202, r.text
        pump([w.n.a], lambda: env.state(mid) == "returned", 40)
        pump([w.n.a], lambda: w.row(mid).updates_state == "restored", 40)
        assert (w.record["EndpointId"], w.record["Status"], w.runs_on) == (1, 1, {1})


# --- the polling of 2.45 -------------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["unhealthy", "restart"])
def test_a_polled_stack_goes_back_after_its_start_had_settled(
    env: Env, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """The record is made inactive on the new node once the start settled: the rollback still
    knows how it ended, and no poll starts the stack there after the stop."""
    with ExitStack() as stack:
        w = World(env, stack, interval="5m")
        w.p.source_interval = "5m"
        mid = moving(env, w, "updates")
        for type_ in ("stack.stop", "stack.remove"):
            answer = w.n.b.answers[type_]

            def polled(op: pb.Operation, answer: Any = answer) -> Any:
                found = answer(op)
                w.p.poll()
                assert w.runs_on == set(), w.log
                return found

            w.n.b.answers[type_] = polled
        migrations = runtime_of(env.client).migrations
        assert migrations is not None
        died = dies_after(monkeypatch, "quiet") if fault == "restart" else [True]
        w.n.b.answers["stack.start"] = _not_healthy_check
        go_on(env, mid)
        if fault == "restart":
            pump(w.n.agents, lambda: bool(died), 40)
            call(env.client, migrations.recover)
        body = ends(env, w, mid, "rolled_back", "rollback_failed")
        assert body["state"] == "rolled_back", body
        put_back(env, w, mid, 1)


# --- a node linked to another Portainer meanwhile ------------------------------------------------


@pytest.mark.parametrize("which", ["old", "new"])
def test_another_instance_is_never_asked(env: Env, which: str) -> None:
    """It has a stack with the same number, name and environment: somebody else's."""
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moving(env, w)
        before = len(w.p.calls)
        endpoint, node = (1, w.n.na) if which == "old" else (2, w.n.nb)
        other = second_instance(env, w.p, node)
        other.fake.stacks = [stack_record(STACK, "example", endpoint)]
        go_on(env, mid)
        body = ends(env, w, mid, "rolled_back")
        assert body["failure_reason"] == "portainer_unavailable" and w.runs_on == {1}
        assert "start" not in w.p.names()
        if which == "new":
            put_back(env, w, mid, 1)
        else:
            pump(w.n.agents, lambda: w.row(mid).updates_state == "restore_pending", 20)
            assert w.p.calls[before:] == []
            assert env.get(mid)["updates"]["state"] == "restore_pending"
        assert other.fake.requests == [] and other.deleted == [] and other.created == []


# --- a restart while the record goes back --------------------------------------------------------


def dies_after(monkeypatch: pytest.MonkeyPatch, name: str) -> list[bool]:
    """The central stops right after ``move.<name>``, before what it did is noted."""
    real = getattr(move, name)
    died: list[bool] = []

    async def once(*args: Any, **kwargs: Any) -> Any:
        found = await real(*args, **kwargs)
        if not died:
            died.append(True)
            raise RuntimeError("the central stopped")
        return found

    monkeypatch.setattr(move, name, once)
    return died


def test_a_restart_while_the_rollback_takes_the_record_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    died = dies_after(monkeypatch, "rollback_record")
    with ExitStack() as stack:
        w = World(env, stack)
        w.p.start = "fail"
        mid = moving(env, w)
        go_on(env, mid)
        pump(w.n.agents, lambda: bool(died), 40)
        call(env.client, runtime_of(env.client).migrations.recover)  # type: ignore[union-attr]
        ends(env, w, mid, "rolled_back")
        put_back(env, w, mid, 1)


def test_a_restart_while_a_return_takes_the_record_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = moved(env, w)
        died = dies_after(monkeypatch, "back_to_origin")
        go_back(env, mid)
        pump(w.n.agents, lambda: bool(died), 40)
        call(env.client, runtime_of(env.client).migrations.recover)  # type: ignore[union-attr]
        ends(env, w, mid, "returned")
        put_back(env, w, mid, 1)


# --- a stack that insists on downloading its images (first instance, 31 Dec) ----------------------


def _with_a_network(op: pb.Operation) -> pb.OperationResult:
    result = source_check(op)
    net = result.migration_source_check.networks.add()
    net.spec.name, net.spec.driver = "example_default", "bridge"
    return result


@LINES
@pytest.mark.parametrize("registry", [False, True])
def test_a_forced_download_does_not_reach_the_registry(
    env: Env, version: str, registry: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pull_policy: always``: Portainer's start would download images that are there already.
    The agent creates the containers from the copied images, and Portainer gets its record."""
    monkeypatch.setattr(routes, "insists", lambda _bundle: True)
    with ExitStack() as stack:
        w = World(env, stack, version=version, git=True)
        w.n.a.answers["migration.source.check"] = _with_a_network
        w.read_definition()
        mid = switched(env, w.n, images_from="registry") if registry else switched(env, w.n)
        body = env.get(mid)
        assert body["state"] == "pending_confirmation", body
        assert body["route"] == "portainer_move"
        assert body["choices"]["images_from"] == ("registry" if registry else "old_node")
        assert ("portainer@2" in w.log) is registry, w.log
        assert ("restore.stack.recreate@2" in w.log) is not registry, w.log
        # The agent does not make the stack's own network: it is prepared before, as Compose would.
        checks = w.n.b.of_type("migration.check")
        asked = [n.spec.name for o in checks for n in o.migration_check.networks]
        assert ("example_default" in asked) is not registry, asked
        assert w.runs_on == {2} and w.record["EndpointId"] == 2
        confirmed(env, w.n, mid)
        put_back(env, w, mid, 2)


def test_an_agent_that_cannot_create_it_goes_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes, "insists", lambda _bundle: True)
    with ExitStack() as stack:
        w = World(env, stack)
        w.read_definition()
        w.n.b.answers["restore.stack.recreate"] = lambda op: pb.OperationResult(
            operation_id=op.operation_id, outcome=pb.OPERATION_OUTCOME_FAILED
        )
        mid = switched(env, w.n)
        assert env.get(mid)["state"] == "rolled_back", env.get(mid)
        put_back(env, w, mid, 1)
