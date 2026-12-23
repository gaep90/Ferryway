# ruff: noqa: F811  (the restore tests' fixtures are imported by name)
"""Portainer's Git updates of the stack a restore on another node leaves stopped on the old one
(design of the phase 2 routes, 1.3). Every value is invented."""

from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx2 as httpx
import pytest
from sqlalchemy import select, update

from ferryway_central.clock import utcnow
from ferryway_central.db.models_restore import Restore, StackKeyClaim
from ferryway_central.portainer import updates
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.fake_portainer import WEBHOOK, MovingPortainer, git_stack
from tests.helpers import step_up
from tests.migration_fixtures import link_portainer
from tests.restore_fixtures import FakeAgent, add_copy, default_answer, pump
from tests.stage6 import agent_session, call, runtime_of
from tests.test_migration_routes import change, in_portainer
from tests.test_restores import (  # noqa: F401  (fixtures)
    Env,
    _post_while_pumping,
    c,
    empty_inventory,
    env,
    plan,
    run_to_end,
    setup_node,
    two_nodes,
)


class Old:
    """The stack is number 5 of the Portainer that manages node A; node B is a Docker node."""

    def __init__(self, env: Env, stack: ExitStack) -> None:
        self.env = env
        self.na, self.nb = two_nodes(env)
        wa, _ = stack.enter_context(agent_session(env.agent, self.na))
        wb, _ = stack.enter_context(agent_session(env.agent, self.nb))
        setup_node(env, wa)
        wb.send_bytes(pb.Frame(inventory=empty_inventory()).SerializeToString())
        self.copy_id = add_copy(env.client)
        link_portainer(env.client, self.na.node_id)
        in_portainer(env)
        self.p = MovingPortainer()
        self.p.fake.key = "test-only-portainer-key"
        self.p.fake.stacks = [git_stack(5, "example", 1, interval="5m")]
        self.p.source_interval = "5m"
        runtime = runtime_of(env.client)
        assert runtime.portainer is not None
        runtime.portainer.transport = lambda _a: httpx.MockTransport(self.p.handle)
        self.a = FakeAgent(wa)
        self.b = FakeAgent(wb, inventory=empty_inventory())
        self.webhook_while_stopped: list[int] = []

        def stopped(op: pb.Operation) -> Any:
            self.webhook_while_stopped.append(self.p.webhook())
            self.p.poll()
            assert self.p.running == set()
            return default_answer(op)

        def recreated(op: pb.Operation) -> Any:
            self.b.inventory = fx.default_inventory()
            return default_answer(op)

        self.a.answers["stack.stop"] = stopped
        self.b.answers["restore.stack.recreate"] = recreated
        stack.callback(lambda: self.violated())

    def violated(self) -> None:
        assert self.p.violations == []

    @property
    def agents(self) -> list[FakeAgent]:
        return [self.a, self.b]

    def run(self) -> tuple[str, dict[str, Any]]:
        rid = plan(
            self.env,
            self.agents,
            stack_id=self.env.stack_id(),
            copy_id=str(self.copy_id),
            mode="full_stack",
            target_node_id=self.nb.node_id,
        )
        yellow = [c["id"] for c in self.env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = self.env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(self.env.c, self.env.admin.secret),
        )
        assert r.status_code == 202, r.text
        return rid, run_to_end(self.env, self.agents, rid)

    def state(self) -> str | None:
        found: str | None = self.env.rows(select(Restore.updates_state))[0]
        return found


def test_paused_while_the_old_stack_is_left_there(env: Env) -> None:
    with ExitStack() as stack:
        o = Old(env, stack)
        rid, body = o.run()
        assert body["run_state"] == "succeeded", body
        assert o.webhook_while_stopped == [404]
        pump(o.agents, lambda: o.state() == "suspended")
        assert env.restore(rid)["updates"] == {
            "state": "suspended",
            "kinds": ["webhook", "polling"],
        }
        assert o.p.webhook() == 404
        # The old stack is gone from its node: nothing is left to put back.
        change(env, update(StackKeyClaim).values(closed_reason="gone", closed_at=utcnow()))
        pump(o.agents, lambda: o.state() == "dropped")
        assert env.rows(select(Restore.origin_auto_update)) == [None]


def test_put_back_when_the_restore_goes_back(env: Env) -> None:
    with ExitStack() as stack:
        o = Old(env, stack)
        o.b.answers["restore.data"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
        )
        _rid, body = o.run()
        assert body["run_state"] == "failed" and o.a.of_type("stack.start"), body
        pump(o.agents, lambda: o.state() == "restored")
        record = o.p.record(5)
        assert record is not None and record["Status"] == 1
        assert record["AutoUpdate"]["Webhook"] == WEBHOOK


def test_nothing_is_stopped_when_they_cannot_be_paused(env: Env) -> None:
    with ExitStack() as stack:
        o = Old(env, stack)
        o.p.git_status = 500
        _rid, body = o.run()
        assert body["failure_reason"] == "updates_not_suspended", body
        assert not o.a.of_type("stack.stop") and not o.b.of_type("restore.stack.recreate")
        o.p.git_status = 200
        pump(o.agents, lambda: o.state() == "restore_pending" or o.state() == "restored")
        env.c.advance(seconds=121)
        pump(o.agents, lambda: o.state() == "restored")


def test_try_again_asks_portainer_at_once(env: Env) -> None:
    """``portainer-retry`` of a restore that ended, as of a migration: no wait of 2 minutes."""
    with ExitStack() as stack:
        o = Old(env, stack)

        def failed(op: pb.Operation) -> pb.OperationResult:
            o.p.git_status = 500  # paused before the stop; Portainer refuses the put back
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
            )

        o.b.answers["restore.data"] = failed
        rid, body = o.run()
        assert body["run_state"] == "failed", body
        url = f"/api/v1/restores/{rid}/portainer-retry"

        def tried() -> bool:
            bag = (env.rows(select(Restore.result))[0] or {}).get("updates") or {}
            return o.state() == "restore_pending" and bool(bag.get("next_try"))

        pump(o.agents, tried)
        o.p.git_status = 200
        r = env.client.post(url)
        assert r.status_code == 200, r.text
        pump(o.agents, lambda: o.state() == "restored")
        r = env.client.post(url)
        assert r.status_code == 409 and r.json()["code"] == "not_waiting", r.text


def test_a_lost_node_is_restored_even_if_portainer_does_not_answer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Portainer may have been on the node that is lost: nothing runs there to protect."""
    with ExitStack() as stack:
        o = Old(env, stack)
        o.p.fake.down = True
        restores = runtime_of(env.client).restores
        assert restores is not None
        real = restores._connected
        gone = UUID(o.na.node_id)
        monkeypatch.setattr(restores, "_connected", lambda n: n != gone and real(n))
        _rid, body = o.run()
        assert body["run_state"] == "succeeded", body
        assert body["origin_action"] == "unreachable" and not o.a.of_type("stack.stop")


def test_a_blocked_rollback_keeps_them_paused_until_start_anyway(env: Env) -> None:
    with ExitStack() as stack:
        o = Old(env, stack)

        def failed(op: pb.Operation) -> pb.OperationResult:
            if op.type == "stack.stop":
                return pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_DOCKER),
                )
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                restore_stack_recreate=pb.RestoreStackRecreateResult(
                    failure=pb.RESTORE_FAILURE_START,
                    stack_key="compose:example",
                    containers=[pb.RestoreContainerState(name="example-app-1")],
                ),
            )

        o.b.answers.update({"restore.stack.recreate": failed, "stack.stop": failed})
        rid, body = o.run()
        assert body["failure_reason"] == "rollback_blocked", body
        for _ in range(3):
            call(env.client, runtime_of(env.client).restores.sweep)  # type: ignore[union-attr]
        assert o.state() == "suspended" and o.p.webhook() == 404
        env.c.advance(seconds=31)
        r = _post_while_pumping(
            env, o.agents, f"/api/v1/restores/{rid}/start-anyway", {"name": "example"}
        )
        assert r.status_code == 202, r.text
        pump(o.agents, lambda: o.state() == "restored")


@pytest.mark.parametrize("fault", ["written_again", "silent"])
def test_updates_that_may_be_on_again_stop_the_recreate(
    env: Env, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr(updates, "SILENT_PAUSE", 0.2)
    monkeypatch.setattr(updates, "SILENT", timedelta(seconds=1))
    with ExitStack() as stack:
        o = Old(env, stack)

        def restored(op: pb.Operation) -> Any:
            record = o.p.record(5)
            assert record is not None
            if fault == "silent":
                o.p.fake.down = True
            else:
                # A redeploy that had begun before the pause ends now.
                record["AutoUpdate"] = {"Webhook": WEBHOOK, "Interval": ""}
                o.p.git_status = 500
            return default_answer(op)

        o.b.answers["restore.data"] = restored
        _rid, body = o.run()
        assert body["failure_reason"] == "updates_not_suspended", body
        assert o.a.of_type("stack.start") and not o.b.of_type("restore.stack.recreate")
        o.p.fake.down, o.p.git_status = False, 200
        env.c.advance(seconds=121)
        pump(o.agents, lambda: o.state() == "restored")


def test_a_restart_of_the_central_puts_them_back(env: Env) -> None:
    with ExitStack() as stack:
        o = Old(env, stack)
        restores = runtime_of(env.client).restores
        assert restores is not None
        recovered: list[bool] = []

        def failed(_op: pb.Operation) -> pb.OperationResult:
            assert o.state() == "suspended"
            call(env.client, restores.recover)
            recovered.append(True)
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
            )

        o.b.answers["restore.data"] = failed
        _rid, body = o.run()
        assert recovered and body["run_state"] == "failed", body
        pump(o.agents, lambda: o.state() == "restored")
