# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""Migration safety (phase 2 review): the Portainer route waits while Portainer deploys and
never runs the stack on both nodes, a rollback touches the new node only when the switch made
something there, an incomplete final copy rolls back, an admin-closed stop keeps its possible
hold, "Retry the stop on the new node" and the gates of "Start on the old node", the Portainer
stack deleted by "Remove what was left", and an idle sweep that does not queue at SQLite's
write gate. Fake agents over the channel and a fake Portainer; every value is invented."""

import asyncio
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from ferryway_central.clock import utcnow
from ferryway_central.db.models import AuditEntry, Operation, Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restores import model as rmodel
from ferryway_central.restores import plan as rplan
from tests import inventory_fixtures as fx
from tests import secrets_fixtures as sx
from tests.agents import wait_until
from tests.fake_portainer import CreatingPortainer, stack_record
from tests.helpers import step_up
from tests.migration_fixtures import copy_answer
from tests.migration_seed import lose
from tests.restore_fixtures import default_answer
from tests.stage4 import compose_result
from tests.stage6 import META, call, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    _unhealthy,
    accept_all,
    c,
    env,
    plan,
    post_pumping,
    precopied,
    pump,
    stopped_inventory,
    switched,
)

PORTAINER_API_KEY = "test-only-portainer-key"


@pytest.fixture
def portainer(env: Env, monkeypatch: pytest.MonkeyPatch) -> Iterator[CreatingPortainer]:
    """The fake Portainer of the instance ``link_portainer`` adds; every stack can be created
    as a Portainer string stack named ``example``."""
    fake = CreatingPortainer()
    fake.fake.key = PORTAINER_API_KEY
    runtime_of(env.client).portainer.transport = fake.transport  # type: ignore[union-attr]

    def route(bundle: Any, kind: str) -> tuple[bool, str | None, dict[str, Any] | None]:
        return (
            True,
            None,
            {
                "name": "example",
                "file": "services:\n  app:\n    image: busybox:1.37\n",
                "env": [{"name": "DB_PASSWORD", "value": sx.PORTAINER_ENV_SECRET}],
            },
        )

    monkeypatch.setattr(rplan, "portainer_route", route)
    yield fake


def _deploy_wait(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(rmodel, "portainer_deploy_wait", lambda _h: timedelta(seconds=seconds))


def _switch(env: Env, mid: str) -> None:
    r = env.client.post(
        f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
    )
    assert r.status_code == 202, r.text


def _start_origin(env: Env, n: Nodes, mid: str) -> Any:
    env.c.advance(seconds=31)
    url = f"/api/v1/migrations/{mid}/start-origin"
    return post_pumping(env, n.agents, url, {"name": "example"})


def _not_healthy_check(op: pb.Operation) -> pb.OperationResult | None:
    if op.stack_start.mode != pb.STACK_START_MODE_CHECK:
        return default_answer(op)
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        detail="not_healthy",
        stack_start=pb.StackStartResult(
            failure=pb.STACK_FAILURE_NOT_HEALTHY,
            containers=[pb.RestoreContainerState(name="example-app-1", status="exited")],
        ),
    )


# --- Portainer route ----------------------------------------------------------------------


def test_portainer_still_deploying_blocks_the_switch(
    env: Env, portainer: CreatingPortainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Portainer 2.45 answers the create while ``compose up`` still runs: the health check
    waits for it, and a deployment that does not end leaves the old stack down
    (``rollback_failed``) instead of starting it while the new one may still come up.
    "Start on the old node" is refused while Portainer still deploys."""
    portainer.deploy_states = [3]
    _deploy_wait(monkeypatch, 2)
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = switched(env, n)
        body = env.get(mid)
        assert body["state"] == "rollback_failed", body["failure_reason"]
        assert body["failure_reason"] == "portainer_deploy_unknown"
        assert portainer.posts == 1 and portainer.created[0]["endpoint"] == 2
        assert not n.a.of_type("stack.start"), "the old stack stays down"
        assert not n.b.of_type("stack.start"), "no health check before the deployment ends"
        assert not n.b.of_type("stack.stop")
        assert ("not_restarted", "portainer_deploy_unknown") in env.alerts.events
        r = _start_origin(env, n, mid)
        assert r.status_code == 409 and r.json()["code"] == "portainer_deploying", r.text
        # Portainer reports the deployment failed: the old node may start again.
        portainer.deploy_states = [4]
        r = _start_origin(env, n, mid)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 30)
        assert n.a.of_type("stack.start")[0].stack_start.mode == pb.STACK_START_MODE_HELD


def test_portainer_rollback_deletes_the_stack_and_leaks_nothing(
    env: Env, portainer: CreatingPortainer, caplog: pytest.LogCaptureFixture
) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack, b={"stack.start": _not_healthy_check})
        mid = switched(env, n)
        body = env.get(mid)
        assert body["state"] == "rolled_back", body
        assert body["failure_reason"] == "not_healthy"
        assert portainer.deleted == [77]
        stop = n.b.of_type("stack.stop")[0].stack_stop
        assert stop.stack_key == "compose:example" and stop.set_restart_policy_no
        assert n.b.of_type("stack.remove") and n.a.of_type("stack.start")
        assert not (body["prepared"] or {}).get("portainer_stack")
        assert ("rolled_back", "not_healthy") in env.alerts.events
        # The create's body carries the definition's environment values: never stored,
        # answered or logged (tests/test_migration_secrets.py scans everything else too).
        assert portainer.created[0]["env"][0]["value"] == sx.PORTAINER_ENV_SECRET
        texts = [
            env.client.get(f"/api/v1/migrations/{mid}").text,
            env.client.get("/api/v1/migrations").text,
            caplog.text,
            repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
            repr(
                [
                    (r.result, r.preflight, r.arrival_objects)
                    for r in env.rows(select(StackMigration))
                ]
            ),
            repr([(o.params, o.result) for o in env.rows(select(Operation))]),
        ]
        for text in texts:
            assert sx.PORTAINER_ENV_SECRET not in text


def test_portainer_delete_refused_blocks_the_rollback(
    env: Env, portainer: CreatingPortainer
) -> None:
    """The Portainer stack stays on the new node: a start or redeploy there would run it on
    both nodes, so the old node is not started (``rollback_failed``)."""
    portainer.delete_error = True
    with ExitStack() as stack:
        n = Nodes(env, stack, b={"stack.start": _not_healthy_check})
        mid = switched(env, n)
        body = env.get(mid)
        assert body["state"] == "rollback_failed" and body["failure_reason"] == "rollback_blocked"
        assert n.b.of_type("stack.stop") and n.b.of_type("stack.remove")
        assert not n.a.of_type("stack.start")
        assert (body["prepared"] or {}).get("portainer_stack")


def test_a_portainer_name_taken_after_the_checks_touches_nothing(
    env: Env, portainer: CreatingPortainer
) -> None:
    """Someone else's Portainer stack of that name appears after the checks: the create is
    not sent and the rollback neither stops, deletes nor removes anything on the new node."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = precopied(env, n)
        portainer.fake.stacks.append(stack_record(55, "example", 2))
        _switch(env, mid)
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 40)
        assert env.get(mid)["failure_reason"] == "recreate_failed"
        assert portainer.posts == 0 and portainer.deleted == []
        assert not n.b.of_type("stack.stop") and not n.b.of_type("stack.remove")
        assert [s["Id"] for s in portainer.fake.stacks] == [55]


def test_a_lost_create_answer_is_not_sent_again_too_soon(
    env: Env, portainer: CreatingPortainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The create reached Portainer but its answer was lost, and Portainer lists the stack
    only later: the retry waits for it by name instead of creating it a second time."""
    _deploy_wait(monkeypatch, 30)
    portainer.create_lost = True
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = precopied(env, n)
        _switch(env, mid)
        pump(n.agents, lambda: env.get(mid)["can"]["portainer_retry"], 40)
        assert portainer.posts == 1
        portainer.create_lost = False
        r = env.client.post(f"/api/v1/migrations/{mid}/portainer-retry")
        assert r.status_code == 202, r.text
        for _ in range(30):
            n.a.step(0.05)
            n.b.step(0.05)
        assert portainer.posts == 1, "sent again before Portainer could have stored it"
        portainer.fake.stacks.append(stack_record(77, "example", 2))
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        assert portainer.posts == 1
        row = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert row.portainer_stack_id == 77


def test_remove_what_was_left_deletes_the_portainer_stack(
    env: Env, portainer: CreatingPortainer
) -> None:
    """After "back to the old node" on the Portainer route, "Remove what was left" deletes the
    Portainer stack on the new node before removing its containers (P31)."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = switched(env, n)
        assert env.get(mid)["state"] == "pending_confirmation"
        r = env.client.post(
            f"/api/v1/migrations/{mid}/return",
            json={"name": "example", "copy_first": False},
            headers=env.up(),
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "returned", 30)
        assert portainer.deleted == []
        portainer.delete_error = True
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/remove-prepared",
            json={"name": "example"},
            headers=env.up(),
        )
        assert r.status_code == 202, r.text
        refused = UUID(r.json()["operation_id"])

        def failure() -> str | None:
            [op] = env.rows(select(Operation).where(Operation.id == refused))
            return op.failure_reason if op.status == "failed" else None

        pump(n.agents, lambda: failure() is not None, 20)
        assert failure() == "portainer_unavailable"
        assert not n.b.of_type("stack.remove")
        portainer.delete_error = False
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/remove-prepared",
            json={"name": "example"},
            headers=env.up(),
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 20)
        assert portainer.deleted == [77]
        assert not (env.get(mid)["prepared"] or {}).get("portainer_stack")


# --- agent route --------------------------------------------------------------------------


def test_an_incomplete_final_copy_rolls_back(env: Env) -> None:
    """Files the final copy could not read would be deleted on the new node by the restore
    (``--delete``), then for good on the old one by the confirmation."""

    def final_incomplete(op: pb.Operation) -> pb.OperationResult | None:
        out = copy_answer(op)
        if op.migration_copy.mode == pb.MIGRATION_COPY_MODE_FINAL:
            assert out is not None
            out.migration_copy.copy.complete = False
            out.migration_copy.copy.unreadable_count = 2
        return out

    with ExitStack() as stack:
        n = Nodes(env, stack, a={"migration.copy": final_incomplete})
        mid = precopied(env, n)
        data_before = len(n.b.of_type("restore.data"))
        _switch(env, mid)
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 40)
        body = env.get(mid)
        assert body["failure_reason"] == "final_copy_incomplete", body
        assert len(n.b.of_type("restore.data")) == data_before, "nothing written after the copy"
        assert not n.b.of_type("restore.stack.recreate") and not n.b.of_type("stack.stop")
        assert n.a.of_type("stack.start")


def test_a_recreate_refused_before_creating_touches_nothing(env: Env) -> None:
    """``stack_exists``: another stack holds the key on the new node. The rollback neither
    stops nor removes it."""

    def exists(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            detail="stack_exists",
            restore_stack_recreate=pb.RestoreStackRecreateResult(
                failure=pb.RESTORE_FAILURE_STACK_EXISTS
            ),
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.recreate": exists})
        mid = precopied(env, n)
        _switch(env, mid)
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 40)
        assert env.get(mid)["failure_reason"] == "recreate_failed"
        assert n.b.of_type("restore.stack.recreate")
        assert not n.b.of_type("stack.stop") and not n.b.of_type("stack.remove")
        assert n.a.of_type("stack.start")


def test_an_admin_closed_stop_keeps_its_possible_hold(env: Env) -> None:
    """The stop on the old node has no outcome and an administrator closes it: the agent may
    hold the stack stopped (policy "no", a hold that never ends by itself). The migration
    ends ``rollback_failed`` with an alert, and "Start on the old node" releases that hold or
    starts the stack's containers by name."""
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"stack.stop": lambda op: None})
        mid = precopied(env, n)
        _switch(env, mid)
        pump(n.agents, lambda: bool(n.a.of_type("stack.stop")), 40)
        stop = UUID(n.a.of_type("stack.stop")[0].operation_id)
        wait_until(
            lambda: env.rows(select(Operation).where(Operation.id == stop))[0].status == "running",
            10,
        )
        runtime = runtime_of(env.client)
        assert runtime.migrations is not None
        call(env.client, runtime.migrations.to_unknown, [stop], "node_silent")
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/children/{stop}/close",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
        pump(n.agents, lambda: env.state(mid) == "rollback_failed", 20)
        body = env.get(mid)
        assert body["failure_reason"] == "origin_stop_unknown" and body["can"]["start_origin"]
        assert ("not_restarted", "stop_outcome_unknown") in env.alerts.events
        assert not n.a.of_type("migration.copy") or all(
            op.migration_copy.mode != pb.MIGRATION_COPY_MODE_FINAL
            for op in n.a.of_type("migration.copy")
        )
        r = _start_origin(env, n, mid)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 30)
        start = n.a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD and start.hold_operation_id == str(stop)
        assert list(start.containers), "the containers by name when the hold is not there"


def _always_inventory(inventory_id: str) -> pb.Inventory:
    inv = stopped_inventory(inventory_id)
    for s in inv.stacks:
        for ct in s.containers:
            ct.restart_policy = "always"
    return inv


def test_a_failed_arrival_stop_starts_nothing_there(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The undo stops the stack on the new node; one container does not stop. The agent starts
    again what it had stopped (``runStackStop``) unless the stop says ``keep_stopped``
    (``stopRemnant``): then the new node is lost, the administrator starts the old one, and the
    whole stack ran on both."""
    runs_on_new = True

    def stop_fails(op: pb.Operation) -> pb.OperationResult:
        nonlocal runs_on_new
        runs_on_new = not op.stack_stop.keep_stopped
        held = pb.StackStopResult(
            failure=pb.STACK_FAILURE_STOP,
            held=op.stack_stop.keep_stopped,
            hold_operation_id=op.operation_id if op.stack_stop.keep_stopped else "",
        )
        return pb.OperationResult(outcome=pb.OPERATION_OUTCOME_FAILED, stack_stop=held)

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.recreate": _unhealthy, "stack.stop": stop_fails})
        mid = switched(env, n)
        assert env.get(mid)["blocked_by"] == "arrival_stop_failed"
        before = len(n.b.of_type("stack.stop"))
        r = env.client.post(f"/api/v1/migrations/{mid}/arrival-stop")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.get(mid)["can"]["arrival_stop"], 20)
        assert len(n.b.of_type("stack.stop")) == before + 1
        lose(env, monkeypatch, n.nb.node_id)
        env.c.advance(seconds=31)
        url = f"/api/v1/migrations/{mid}/start-origin"
        r = post_pumping(env, [n.a], url, {"name": "example", "arrival_lost": True})
        assert r.status_code == 202, r.text
        pump([n.a], lambda: env.state(mid) == "rolled_back", 20)
        assert n.a.of_type("stack.start"), "the old node runs the stack again"
        assert not runs_on_new
        assert all(op.stack_stop.keep_stopped for op in n.b.of_type("stack.stop"))


def test_retry_the_arrival_stop_before_starting_the_old_node(env: Env) -> None:
    """The arrival stop failed and the stack there was stopped by hand: its containers keep
    the policy ``always``, which Docker starts again when its daemon restarts (Docker docs,
    "Start containers automatically"). "Start on the old node" is refused until "Retry the
    stop on the new node" sets the policy "no"; the migration stays ``rollback_failed`` until
    the start is healthy."""

    def stop_fails(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_STOP),
        )

    started: list[pb.Operation] = []

    def start_later(op: pb.Operation) -> pb.OperationResult | None:
        started.append(op)
        return None

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.recreate": _unhealthy, "stack.stop": stop_fails})
        mid = switched(env, n)
        body = env.get(mid)
        assert body["state"] == "rollback_failed", body["failure_reason"]
        assert body["can"]["arrival_stop"] and body["can"]["start_origin"]
        n.b.inventory = _always_inventory("inv-b-always")
        r = _start_origin(env, n, mid)
        assert r.status_code == 409 and r.json()["code"] == "arrival_restart_policy", r.text

        def stop_ok(op: pb.Operation) -> pb.OperationResult | None:
            n.b.inventory = stopped_inventory("inv-b-stopped")
            return default_answer(op)

        n.b.answers["stack.stop"] = stop_ok
        before = len(n.b.of_type("stack.stop"))
        r = env.client.post(f"/api/v1/migrations/{mid}/arrival-stop")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.get(mid)["can"]["start_origin"], 20)
        stop = n.b.of_type("stack.stop")[before].stack_stop
        assert stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE and stop.set_restart_policy_no
        n.a.answers["stack.start"] = start_later
        r = _start_origin(env, n, mid)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(started), 20)
        body = env.get(mid)
        assert body["state"] == "rollback_failed", "not rolled back before the start's outcome"
        assert not body["can"]["start_origin"] and not body["can"]["arrival_stop"]
        n.a.answers["stack.start"] = default_answer
        result = default_answer(started[0])
        assert result is not None
        from tests.agents import send

        send(n.wa, pb.Frame(operation_result=result))
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 20)
        r = env.client.post(f"/api/v1/migrations/{mid}/arrival-stop")
        assert r.status_code == 409 and r.json()["code"] == "wrong_state", r.text


# --- sweep --------------------------------------------------------------------------------


def test_an_idle_sweep_does_not_wait_for_the_write_gate(env: Env) -> None:
    """With no migration open the 2-second sweep only reads, without queueing behind the
    transactions of the engine's write gate (SQLite)."""
    runtime = runtime_of(env.client)
    migrations = runtime.migrations
    assert migrations is not None

    async def go() -> None:
        async with runtime.session_factory() as db:
            await db.execute(select(Stack.id).limit(1))  # holds the write gate on SQLite
            await asyncio.wait_for(migrations.sweep(), 3.0)
            await db.rollback()

    call(env.client, go)


def test_frame_routing_does_not_wait_for_the_write_gate(env: Env) -> None:
    """Every agent frame asks the backup, restore and migration services whether the
    operation is theirs: reads that never queue at SQLite's write gate (a busy gate ended the
    agent's channel with "database is locked" under load)."""
    from uuid import uuid4

    runtime = runtime_of(env.client)
    assert runtime.migrations is not None and runtime.restores is not None
    assert runtime.backups is not None
    services = (runtime.migrations, runtime.restores, runtime.backups)

    async def go() -> None:
        async with runtime.session_factory() as db:
            await db.execute(select(Stack.id).limit(1))  # holds the write gate on SQLite
            for service in services:
                assert await asyncio.wait_for(service.owns(uuid4()), 3.0) is False
            await db.rollback()

    call(env.client, go)


# --- the recreate asked before the stop ------------------------------------------------------


def test_the_checks_ask_the_new_node_about_the_recreate(env: Env) -> None:
    """Agent route: a definition the agent refuses to recreate is a red row while the stack
    still runs, not a rollback after its stop. Other answers (an image the pre-copy will bring)
    are not rows."""
    answer = pb.RESTORE_FAILURE_IMAGE_UNAVAILABLE

    def check(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_stack_check=pb.RestoreStackRecreateResult(failure=answer),
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.check": check})
        mid = plan(env, n)
        [first] = n.b.of_type("restore.stack.check")
        params = first.restore_stack_check
        assert params.meta_snapshot_id == META and params.repository.password
        assert not params.pull
        recreate = [c for c in env.get(mid)["checks"] if c["check"] == "recreate"]
        assert recreate and all(c["level"] != "red" for c in recreate), recreate
        answer = pb.RESTORE_FAILURE_UNSAFE_SETTING
        r = env.client.post(f"/api/v1/migrations/{mid}/check")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: len(n.b.of_type("restore.stack.check")) == 2)
        pump(n.agents, lambda: env.state(mid) == "ready")
        red = [c for c in env.get(mid)["checks"] if c["level"] == "red"]
        assert [(c["check"], c["outcome"]) for c in red] == [("recreate", "unsafe_setting")]
        accept_all(env, mid)
        r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
        assert r.status_code == 409, r.text


# --- a step whose end could not be stored ---------------------------------------------------


@pytest.mark.parametrize(
    "step", ["stop", "final_copy", "data", "recreate"], ids=lambda s: f"after-{s}"
)
def test_a_finished_step_is_handled_again_after_an_error(
    env: Env, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The child of a step ended but the central failed before storing what follows (a busy
    database; a crash leaves the same rows): the step is handled again from the same result.
    It used to be forgotten and run a second time: a second stop finds nothing running, so a
    later rollback would leave the old stack down, and a second final copy left the first
    snapshot without a catalog row."""
    runtime = runtime_of(env.client)
    migrations = runtime.migrations
    assert migrations is not None
    real = migrations._switch_done
    failures: list[str] = []

    async def failing(mid: UUID, at: str, child: Operation) -> None:
        if at == step and len(failures) < 2:
            failures.append(str(child.id))
            raise RuntimeError("test-only failure")
        await real(mid, at, child)

    monkeypatch.setattr(migrations, "_switch_done", failing)
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = switched(env, n)
        assert env.get(mid)["state"] == "pending_confirmation", env.get(mid)["failure_reason"]
        assert len(failures) == 2 and failures[0] == failures[1]
        assert len(n.a.of_type("stack.stop")) == 1
        finals = [
            op
            for op in n.a.of_type("migration.copy")
            if op.migration_copy.mode == pb.MIGRATION_COPY_MODE_FINAL
        ]
        assert len(finals) == 1
        assert len(n.b.of_type("restore.stack.recreate")) == 1
        [row] = env.rows(select(StackMigration))
        assert row.origin_was_running and row.stopped_containers
        assert not (row.result or {}).get("handling")


def test_a_restart_between_the_stop_and_its_record_starts_the_old_stack_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The central stops after the old stack was stopped and before it stored that: at the
    start it still knows, rolls back and starts the stack again. It used to end the switch as
    "nothing changed" with the stack left stopped."""
    runtime = runtime_of(env.client)
    migrations = runtime.migrations
    assert migrations is not None
    real = migrations._switch_done
    down = [True]

    async def crashed(mid: UUID, at: str, child: Operation) -> None:
        if at == "stop" and down[0]:
            raise RuntimeError("test-only crash")
        await real(mid, at, child)

    monkeypatch.setattr(migrations, "_switch_done", crashed)
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = precopied(env, n)
        _switch(env, mid)

        def stopped() -> bool:
            [row] = env.rows(select(StackMigration))
            return bool((row.result or {}).get("handling"))

        pump(n.agents, stopped, 40)

        async def restart() -> None:
            await migrations.recover()
            down[0] = False

        call(env.client, restart)
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 40)
        body = env.get(mid)
        assert body["failure_reason"] == "central_restarted"
        [start] = n.a.of_type("stack.start")
        assert start.stack_start.mode == pb.STACK_START_MODE_HELD
        assert not n.b.of_type("restore.stack.recreate")


@pytest.mark.parametrize("lost", ["evaluate", "_start_checks"])
def test_checks_cut_short_by_a_busy_database_run_again(
    env: Env, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """The database refuses the last step of the checks, or their start after the pre-copy: the
    next sweep runs them again. The migration used to stay in its checks until a restart of the
    central (end-to-end run of 24 Dec)."""
    migrations = runtime_of(env.client).migrations
    assert migrations is not None
    real = getattr(migrations, lost)
    fail = [False]
    failed: list[bool] = []

    async def busy(mid: UUID, *more: Any) -> None:
        if fail[0]:
            fail[0] = False
            failed.append(True)
            raise OperationalError("BEGIN IMMEDIATE", None, Exception("database is locked"))
        await real(mid, *more)

    monkeypatch.setattr(migrations, lost, busy)

    async def later(seconds: int) -> None:
        await migrations.sweep(utcnow() + timedelta(seconds=seconds))

    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = plan(env, n)
        accept_all(env, mid)
        fail[0] = True
        assert env.client.post(f"/api/v1/migrations/{mid}/precopy").status_code == 202
        pump(n.agents, lambda: bool(failed), 40)
        call(env.client, migrations.idle)
        assert env.state(mid) == "switch_checking"
        before = len(n.a.of_type("migration.source.check"))
        call(env.client, later, 5)  # checks still moving are left alone
        assert len(n.a.of_type("migration.source.check")) == before
        call(env.client, later, 60)
        pump(n.agents, lambda: env.state(mid) == "precopied", 40)
        body = env.get(mid)
        assert body["checks"] and body["failure_reason"] is None


def test_the_outcome_of_a_single_operation_survives_a_busy_database(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operation outside a stretch (a start by hand) reports once: when the database refuses
    to store its outcome, it is stored on a later try."""
    migrations = runtime_of(env.client).migrations
    assert migrations is not None
    monkeypatch.setattr("ferryway_central.migration.service.OUTCOME_RETRY", timedelta(0))
    tries: list[UUID] = []

    async def busy(_mid: UUID, op_id: UUID) -> None:
        tries.append(op_id)
        if len(tries) < 3:
            raise OperationalError("BEGIN IMMEDIATE", None, Exception("database is locked"))

    monkeypatch.setattr(migrations, "_standalone_done", busy)

    async def final() -> None:
        migrations.child_final(uuid4(), None, uuid4())
        await migrations.idle()

    call(env.client, final)
    assert len(tries) == 3 and len(set(tries)) == 1


def test_a_second_switch_after_a_return_knows_the_old_nodes_definition(env: Env) -> None:
    """The definition read on the new node differs a little from the old node's, and an
    inventory with the same Compose hashes does not read it again. After a return the pre-copy
    took the new node's version for the plan and the switch was refused as "the definition
    changed" (end-to-end run of 24 Dec)."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        n.b.reads["compose:example"] = compose_result(dotenv=sx.DOTENV + "ONLY_HERE=1\n")

        def hashes() -> str | None:
            [row] = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))
            return str(row.definition_signature)

        on_a = hashes()
        mid = switched(env, n)
        # The next inventory of the new node: the same Compose hashes as on the old one.
        ops = runtime_of(env.client).ops
        assert ops is not None
        call(env.client, ops.request_inventory, UUID(n.nb.node_id), "system")
        pump(n.agents, lambda: hashes() == on_a, 20)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/return",
            json={"name": "example", "copy_first": False},
            headers=env.up(),
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "returned", 30)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/remove-prepared", json={"name": "example"}, headers=env.up()
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 20)
        n.b.inventory = fx.inventory([], inventory_id="inv-b-empty-again")
        call(env.client, _idle, env)
        r = post_pumping(env, n.agents, f"/api/v1/migrations/{mid}/retry", {})
        assert r.status_code == 201, r.text
        again = str(r.json()["migration_id"])
        pump(n.agents, lambda: env.state(again) == "ready", 30)
        accept_all(env, again)
        r = env.client.post(f"/api/v1/migrations/{again}/precopy")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(again) == "precopied", 30)
        accept_all(env, again)
        _switch(env, again)
        pump(n.agents, lambda: env.state(again) in ("pending_confirmation", "precopied"), 40)
        body = env.get(again)
        assert (body["state"], body["failure_reason"]) == ("pending_confirmation", None)


async def _idle(env: Env) -> None:
    migrations = runtime_of(env.client).migrations
    assert migrations is not None
    await migrations.idle()
