# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""Defects of the switch found by the review of phase 2: a stop or a recreate whose answer is not
a plain success, the old stack started again while the new one is prepared, a switch closed by
the recovery hold, the claim of an open migration, items added after the plan. At every point the
stack runs on one node at most, and a stack left down raises the alert. Every value is invented."""

from contextlib import ExitStack
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Component, Operation
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_restore import StackKeyClaim
from ferryway_central.migration import model as m
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.agents import send, wait_until
from tests.migration_seed import KEY, STOPPED, add_child, go_on, seed, seed_running
from tests.restore_fixtures import default_answer
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    _Held,
    c,
    env,
    pump,
)


def ended(env: Env, mid: str) -> bool:
    return env.get(mid)["state"] not in ("switching", "rolling_back")


def the_row(env: Env) -> StackMigration:
    [row] = env.rows(select(StackMigration))
    assert isinstance(row, StackMigration)
    return row


def stop_answer(outcome: Any, failure: Any, **values: Any) -> Any:
    def answer(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=outcome, stack_stop=pb.StackStopResult(failure=failure, **values)
        )

    return answer


POLICIES = [pb.RestoreContainerPolicy(container="example-app-1", name="unless-stopped")]


def down(*, up: bool) -> list[pb.RestoreContainerState]:
    return [
        pb.RestoreContainerState(name="example-app-1", status="running", up=True),
        pb.RestoreContainerState(name="example-db-1", status="running" if up else "exited", up=up),
    ]


# --- the old stack found running after the switch (F1) ----------------------------------------


def test_the_old_stack_started_again_is_stopped(env: Env) -> None:
    """F1: the stop goes out and the agent stops it again under the hold of the switch."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n)
        send(n.wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-a-again")))
        pump(n.agents, lambda: bool(n.a.of_type("stack.stop")), 30)
        [stop] = n.a.of_type("stack.stop")
        assert stop.stack_stop.stack_key == KEY
        assert stop.stack_stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE
        assert not n.b.of_type("stack.stop")
        assert env.get(mid)["state"] == "pending_confirmation"


# --- a recreate whose answer was lost (F2) ----------------------------------------------------


def test_a_second_recreate_never_hides_the_first(env: Env) -> None:
    """F2: the first recreate made the stack and its answer was lost; the second one is told
    "exists". The new node is stopped before the old one starts."""

    def exists(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_stack_recreate=pb.RestoreStackRecreateResult(
                failure=pb.RESTORE_FAILURE_STACK_EXISTS
            ),
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.recreate": exists})
        mid = seed_running(env, n, "recreate")
        add_child(env, mid, "restore.stack.recreate", n.nb.node_id, result={"failure": "none"})
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        assert env.get(mid)["state"] == "rolled_back"
        [stop], [start] = n.b.of_type("stack.stop"), n.a.of_type("stack.start")
        ops = {str(o.id): o for o in env.rows(select(Operation))}
        finished = ops[stop.operation_id].finished_at
        assert finished is not None and finished <= ops[start.operation_id].created_at


# --- the stop on the old node (F3) ------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_a_stop_that_holds_the_stack_is_undone_by_a_start(env: Env, outcome: str) -> None:
    """F3: the answer is not a success, and yet the stack is held stopped."""
    out, why = {
        "cancelled": (pb.OPERATION_OUTCOME_CANCELLED, pb.STACK_FAILURE_CANCELLED),
        "failed": (pb.OPERATION_OUTCOME_FAILED, pb.STACK_FAILURE_JOURNAL),
    }[outcome]
    answer = stop_answer(out, why, held=True, stopped=STOPPED, previous_policies=POLICIES)
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"stack.stop": answer})
        mid = seed_running(env, n, "stop")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        assert env.get(mid)["state"] == "rolled_back"
        [stop], [start] = n.a.of_type("stack.stop"), n.a.of_type("stack.start")
        assert start.stack_start.mode == pb.STACK_START_MODE_HELD
        assert start.stack_start.hold_operation_id == stop.operation_id
        assert list(start.stack_start.containers) == STOPPED
        assert not n.b.of_type("restore.data")


def test_a_failed_stop_that_leaves_a_container_down_raises_the_alert(env: Env) -> None:
    answer = stop_answer(
        pb.OPERATION_OUTCOME_FAILED, pb.STACK_FAILURE_STOP, held=False, containers=down(up=False)
    )
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"stack.stop": answer})
        mid = seed_running(env, n, "stop")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("rollback_failed", "origin_stop_failed")
        assert body["can"]["start_origin"]
        assert ("not_restarted", "origin_not_healthy") in env.alerts.events


def test_a_failed_stop_undone_by_the_agent_changes_nothing(env: Env) -> None:
    answer = stop_answer(
        pb.OPERATION_OUTCOME_FAILED, pb.STACK_FAILURE_STOP, held=False, containers=down(up=True)
    )
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"stack.stop": answer})
        mid = seed_running(env, n, "stop")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("precopied", "origin_stop_failed")
        assert env.alerts.events == [] and not n.a.of_type("stack.start")


def test_a_second_stop_told_held_is_a_stack_that_may_be_down(env: Env) -> None:
    """F3: an earlier stop of this switch may have worked: an older agent answers "held"."""
    answer = stop_answer(pb.OPERATION_OUTCOME_FAILED, pb.STACK_FAILURE_HELD)
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"stack.stop": answer})
        mid = seed_running(env, n, "stop")
        first = add_child(env, mid, "stack.stop", n.na.node_id)
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("rollback_failed", "origin_stop_unknown")
        assert ("not_restarted", "stop_outcome_unknown") in env.alerts.events
        assert str(the_row(env).stop_operation_id) == first


# --- the old stack started again while the new one is prepared (F9, F14) -----------------------


def test_no_create_while_the_old_stack_runs(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed_running(env, n, "recreate")
        n.a.inventory = fx.default_inventory(inventory_id="inv-a-again")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("rolled_back", "old_stack_running")
        assert not n.b.of_type("restore.stack.recreate")
        assert not n.b.of_type("stack.stop"), "nothing was made on the new node"


def test_no_create_while_the_old_node_does_not_answer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(m, "ORIGIN_SILENT", timedelta(seconds=1), raising=False)
    runtime = runtime_of(env.client)
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed_running(env, n, "recreate")
        real = runtime.channels.get
        away = {n.na.node_id}
        monkeypatch.setattr(runtime.channels, "get", lambda w: None if str(w) in away else real(w))
        go_on(env, mid)
        pump(n.agents, lambda: env.get(mid)["state"] == "rolling_back", 40)
        assert env.get(mid)["failure_reason"] == "origin_unreachable"
        assert not n.b.of_type("restore.stack.recreate")
        away.clear()
        pump(n.agents, lambda: ended(env, mid), 40)
        assert env.get(mid)["state"] == "rolled_back"


def test_the_old_stack_started_during_the_recreate_stops_the_new_one(env: Env) -> None:
    """F9: found before the identity moves. The new stack is stopped, the old one goes on."""
    nodes: list[Nodes] = []

    def recreate(op: pb.Operation) -> pb.OperationResult | None:
        nodes[0].a.inventory = fx.default_inventory(inventory_id="inv-a-again")
        return default_answer(op)

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.recreate": recreate})
        nodes.append(n)
        mid = seed_running(env, n, "recreate")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("rolled_back", "old_stack_running")
        assert n.b.of_type("stack.stop") and n.b.of_type("stack.remove")


# --- a switch closed by the recovery hold (F10) -----------------------------------------------


@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.parametrize("step", ["stop", "final_copy"])
def test_a_switch_closed_by_the_recovery_hold_says_the_stack_may_be_down(
    env: Env, step: str, sent: bool
) -> None:
    if step == "final_copy" and not sent:
        pytest.skip("the stop is recorded at this step")
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed_running(env, n, step)
        child = add_child(env, mid, "stack.stop", n.na.node_id, status="unknown") if sent else ""
        runtime = runtime_of(env.client)
        runtime.recovery_hold = _Held(utcnow())  # type: ignore[assignment]
        go_on(env, mid)
        wait_until(lambda: ended(env, mid), 20)
        body, row = env.get(mid), the_row(env)
        assert body["failure_reason"] == "recovery_hold"
        if not sent:
            assert body["state"] == "precopied" and env.alerts.events == []
            return
        assert body["state"] == "rollback_failed"
        assert ("not_restarted", "recovery_hold") in env.alerts.events
        assert row.stop_operation_id is not None
        if step == "stop":
            assert str(row.stop_operation_id) == child
        assert not n.a.of_type("stack.start"), "nothing is started while held"


# --- the claim of an open migration (F27) -----------------------------------------------------


@pytest.mark.parametrize("state", ["pending_confirmation", "returned"])
def test_the_claim_of_an_open_migration_is_not_forgotten(env: Env, state: str) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        seed(env, n)

        async def final() -> None:
            async with runtime_of(env.client).session_factory() as db:
                row = await db.scalar(select(StackMigration))
                assert row is not None
                row.state = state
                await db.commit()

        call(env.client, final)
        [claim] = env.rows(select(StackKeyClaim))
        r = env.client.post(
            f"/api/v1/stacks/{claim.stack_id}/claims/{claim.id}/forget", json={"name": "example"}
        )
        [claim] = env.rows(select(StackKeyClaim))
        if state == "returned":
            assert r.status_code == 200, r.text
            assert claim.closed_at is not None
        else:
            assert (r.status_code, r.json()["code"]) == (409, "migration_open")
            assert claim.closed_at is None


# --- volumes added after the plan (F4) --------------------------------------------------------


def with_uploads(inventory_id: str, *, state: str = "running") -> pb.Inventory:
    """The default inventory with a volume the migration does not know."""
    inv = fx.default_inventory(inventory_id=inventory_id)
    for s in inv.stacks:
        for ct in s.containers:
            ct.state = state
    [app] = [s for s in inv.stacks if s.key == KEY]
    app.containers[0].mounts.append(fx.volume("example_uploads", "/uploads"))
    inv.volumes.append(
        pb.InvVolume(
            name="example_uploads",
            driver="local",
            kind=pb.VOLUME_KIND_LOCAL,
            compose_project="example",
            compose_volume="uploads",
        )
    )
    return inv


def report_uploads(env: Env, n: Nodes) -> None:
    send(n.wa, pb.Frame(inventory=n.a.inventory))

    def there() -> bool:
        rows = env.rows(select(Component).where(Component.kind == "volume"))
        return "example_uploads" in {r.key for r in rows if r.present}

    pump(n.agents, there, 30)


def test_a_volume_added_after_the_precopy_stops_the_switch_before_the_stop(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed_running(env, n, "definition")
        n.a.inventory = with_uploads("inv-a-uploads")
        report_uploads(env, n)
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("precopied", "items_changed")
        assert not n.a.of_type("stack.stop")


def test_a_volume_added_after_the_stop_undoes_the_switch(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed_running(env, n, "recreate")
        n.a.inventory = with_uploads("inv-a-uploads", state="exited")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("rolled_back", "items_changed")
        assert not n.b.of_type("restore.stack.recreate")


def test_the_checks_name_a_volume_added_after_the_precopy(env: Env) -> None:
    """The checks take the stack as it is now; only a new pre-copy opens the switch again."""
    from tests.test_migration_flow import accept_all, precopied

    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = precopied(env, n)
        n.a.inventory = with_uploads("inv-a-uploads")
        report_uploads(env, n)

        def check() -> dict[str, Any]:
            r = env.client.post(f"/api/v1/migrations/{mid}/check")
            assert r.status_code == 202, r.text
            pump(n.agents, lambda: env.get(mid)["state"] == "precopied", 30)
            return accept_all(env, mid)

        body = check()
        rows = {f"{r['check']}.{r['outcome']}": r for r in body["checks"]}
        assert rows["items.changed"]["params"]["items"] == ["example_uploads"]
        assert "example_uploads" in {i["source"] for i in the_row(env).items}
        assert not body["can"]["switch"] and body["can"]["precopy"]
        r = env.client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
        )
        assert (r.status_code, r.json()["code"]) == (409, "items_changed"), r.text
        r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.get(mid)["state"] == "precopied", 40)
        body = env.get(mid)
        assert "items.changed" not in {f"{r['check']}.{r['outcome']}" for r in body["checks"]}
        assert body["can"]["switch"]
        assert "example_uploads" in [
            op.restore_volume_create.name for op in n.b.of_type("restore.volume.create")
        ]
