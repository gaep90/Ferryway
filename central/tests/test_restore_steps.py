"""The restore's step machine when the end of a step cannot be stored: the central fails (a busy
database) or stops after a step's operation ended and before what follows from it is stored."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.db.models import Operation
from ferryway_central.db.models_restore import Restore
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restores.alerting import StackRef
from tests.agents import add_node, send
from tests.helpers import step_up
from tests.restore_fixtures import FakeAgent, add_copy, default_answer, pump
from tests.stage6 import agent_session, call, runtime_of
from tests.test_restores import (
    Env,
    _first_target,
    _restic_fails,
    _start_in_place,
    c,
    empty_inventory,
    env,
    plan,
    run_to_end,
    setup_node,
    two_nodes,
)

__all__ = ["c", "env"]  # fixtures


class Interrupted:
    """The handling of the ended operations of one type fails before it stores anything:
    ``times`` times (the sweep goes on), or, with ``crash``, once: nothing moves any more until
    :meth:`restart`, as when the central stops there."""

    def __init__(
        self,
        env: Env,
        monkeypatch: pytest.MonkeyPatch,
        type_: str,
        *,
        times: int = 2,
        crash: bool = False,
    ) -> None:
        restores = runtime_of(env.client).restores
        assert restores is not None
        self.env, self.restores = env, restores
        self.hits: list[UUID] = []
        self.down = False
        handle, advance = restores._on_child_done, restores._advance_once

        async def failing(restore_id: UUID, child: Operation) -> None:
            if child.type == type_ and len(self.hits) < (1 if crash else times):
                self.hits.append(child.id)
                self.down = crash
                raise RuntimeError("test-only failure")
            await handle(restore_id, child)

        async def stopped(restore_id: UUID) -> bool:
            return False if self.down else await advance(restore_id)

        monkeypatch.setattr(restores, "_on_child_done", failing)
        monkeypatch.setattr(restores, "_advance_once", stopped)

    def restart(self, agents: list[FakeAgent]) -> None:
        pump(agents, lambda: self.down)

        async def go() -> None:
            await self.restores.recover()
            self.down = False

        call(self.env.client, go)


def _once_held() -> Callable[[pb.Operation], pb.OperationResult | None]:
    """A node's in-place stop as the agent does it: a second one, while the first holds the
    stack, is refused and names no hold."""
    seen: list[str] = []

    def answer(op: pb.Operation) -> pb.OperationResult | None:
        seen.append(op.operation_id)
        if len(seen) == 1:
            return default_answer(op)
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            detail="held",
            stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_HELD),
        )

    return answer


def _in_place(env: Env, stack: ExitStack[Any], **answers: Any) -> tuple[FakeAgent, UUID]:
    node = add_node(env.client, env.agent, env.c, env.admin)
    ws, _ = stack.enter_context(agent_session(env.agent, node))
    setup_node(env, ws)
    return FakeAgent(ws, answers={"stack.stop": _once_held(), **answers}), add_copy(env.client)


def _full_stack(
    env: Env, stack: ExitStack[Any], origin: dict[str, Any], arrival: dict[str, Any]
) -> tuple[FakeAgent, FakeAgent, str]:
    na, nb = two_nodes(env)
    wa, _ = stack.enter_context(agent_session(env.agent, na))
    wb, _ = stack.enter_context(agent_session(env.agent, nb))
    setup_node(env, wa)
    send(wb, pb.Frame(inventory=empty_inventory()))
    copy_id = add_copy(env.client)
    a = FakeAgent(wa, answers=origin)
    b = FakeAgent(wb, inventory=empty_inventory(), answers=arrival)
    rid = plan(
        env,
        [a, b],
        stack_id=env.stack_id(),
        copy_id=str(copy_id),
        mode="full_stack",
        target_node_id=nb.node_id,
    )
    yellow = [x["id"] for x in env.restore(rid)["checks"] if x["level"] == "yellow"]
    r = env.client.post(
        f"/api/v1/restores/{rid}/start",
        json={"name": "example", "accept_warnings": yellow},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 202, r.text
    return a, b, rid


def _handled(env: Env) -> bool:
    [row] = env.rows(select(Restore))
    return not (row.result or {}).get("handling")


# --- an error, then the central goes on ---------------------------------------------------------


@pytest.mark.parametrize("type_", ["stack.stop", "restore.data", "stack.start"])
def test_in_place_step_runs_once_after_an_error(
    env: Env, monkeypatch: pytest.MonkeyPatch, type_: str
) -> None:
    broken = Interrupted(env, monkeypatch, type_)
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        ran = [o.type for o in a.ops if o.type in ("stack.stop", "restore.data", "stack.start")]
        assert ran == ["stack.stop", "restore.data", "stack.start"], (
            ran,
            body["failure_reason"],
            env.alerts.events,
        )
        assert body["run_state"] == "succeeded", body["failure_reason"]
        assert len(broken.hits) == 2 and broken.hits[0] == broken.hits[1]
        [stop], [start] = a.of_type("stack.stop"), a.of_type("stack.start")
        assert start.stack_start.hold_operation_id == stop.operation_id
        assert _handled(env)


@pytest.mark.parametrize("type_", ["stack.stop", "restore.data", "restore.stack.recreate"])
def test_full_stack_step_runs_once_after_an_error(
    env: Env, monkeypatch: pytest.MonkeyPatch, type_: str
) -> None:
    broken = Interrupted(env, monkeypatch, type_)
    with ExitStack() as stack:
        a, b, rid = _full_stack(env, stack, {}, {})
        body = run_to_end(env, [a, b], rid)
        ran = [len(a.of_type("stack.stop"))]
        ran += [len(b.of_type(t)) for t in ("restore.data", "restore.stack.recreate")]
        assert ran == [1, 1, 1], (ran, body["failure_reason"])
        assert body["run_state"] == "succeeded", body["failure_reason"]
        assert len(broken.hits) == 2 and broken.hits[0] == broken.hits[1]
        assert _handled(env)


def test_a_refused_volume_still_ends_the_run_after_an_error(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The volumes step has one operation per volume: the failure of the first is not passed
    over for the next one, and nothing is written."""

    def exists(op: pb.Operation) -> pb.OperationResult | None:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
            restore_volume_create=pb.RestoreVolumeCreateResult(
                failure=pb.RESTORE_FAILURE_NONE, existed=True
            ),
        )

    Interrupted(env, monkeypatch, "restore.volume.create", times=1)
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        first = [exists]
        a.answers["restore.volume.create"] = lambda op: (
            first.pop()(op) if first else default_answer(op)
        )
        node_id = str(env.rows(select(Operation.node_id).limit(1))[0])
        rid = plan(
            env,
            [a],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="new_volumes",
            target_node_id=node_id,
        )
        r = env.client.post(f"/api/v1/restores/{rid}/start", json={})
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert not a.of_type("restore.data"), "written into a volume that was already there"
        assert body["failure_reason"] == "target_exists", body["run_state"]
        assert len(a.of_type("restore.volume.create")) == 1


def test_an_unhealthy_stack_left_on_the_arrival_node_is_alerted_after_an_error(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to go back to (the origin was already stopped): the stack stays, not healthy, on
    the arrival node, and the alert that says so is not lost with one error."""

    def nothing_ran(op: pb.Operation) -> pb.OperationResult | None:
        result = default_answer(op)
        assert result is not None
        del result.stack_stop.stopped[:]
        return result

    def unhealthy(op: pb.Operation) -> pb.OperationResult | None:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            detail="health",
            restore_stack_recreate=pb.RestoreStackRecreateResult(
                failure=pb.RESTORE_FAILURE_NOT_HEALTHY,
                stack_key="compose:example",
                containers=[pb.RestoreContainerState(name="example-app-1", status="restarting")],
            ),
        )

    real = env.alerts.stack_not_restarted
    failures: list[str] = []

    async def failing(ref: StackRef, containers: list[str], reason: str) -> None:
        if not failures:
            failures.append(reason)
            raise RuntimeError("test-only failure")
        await real(ref, containers, reason)

    monkeypatch.setattr(env.alerts, "stack_not_restarted", failing)
    with ExitStack() as stack:
        a, b, rid = _full_stack(
            env, stack, {"stack.stop": nothing_ran}, {"restore.stack.recreate": unhealthy}
        )
        body = run_to_end(env, [a, b], rid)
        assert body["failure_reason"] == "not_healthy", body["steps"]
        assert failures == ["not_healthy"]
        assert ("not_restarted", "not_healthy") in env.alerts.events
        assert len(b.of_type("restore.stack.recreate")) == 1


# --- the central stops there --------------------------------------------------------------------


def test_restart_after_the_in_place_stop_starts_the_stack_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = Interrupted(env, monkeypatch, "stack.stop", crash=True)
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rid = _start_in_place(env, a, copy_id)
        broken.restart([a])
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "central_restarted"
        [stop] = a.of_type("stack.stop")
        starts = a.of_type("stack.start")
        assert len(starts) == 1, f"left stopped, alerts: {env.alerts.events}"
        assert starts[0].stack_start.hold_operation_id == stop.operation_id
        assert not a.of_type("restore.data")


def test_restart_after_the_stop_on_the_origin_starts_the_stack_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = Interrupted(env, monkeypatch, "stack.stop", crash=True)
    with ExitStack() as stack:
        a, b, rid = _full_stack(env, stack, {}, {})
        broken.restart([a, b])
        body = run_to_end(env, [a, b], rid)
        assert body["failure_reason"] == "central_restarted"
        [stop] = a.of_type("stack.stop")
        starts = a.of_type("stack.start")
        assert len(starts) == 1, f"left stopped, alerts: {env.alerts.events}"
        assert starts[0].stack_start.hold_operation_id == stop.operation_id
        assert not b.of_type("restore.data") and not b.of_type("restore.stack.recreate")


def test_restart_after_a_failed_write_still_alerts_the_partial_data(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = Interrupted(env, monkeypatch, "restore.data", crash=True)
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack, **{"restore.data": _restic_fails})
        rid = _start_in_place(env, a, copy_id)
        broken.restart([a])
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "central_restarted"
        [data] = a.of_type("restore.data")
        assert len(a.of_type("stack.start")) == 1
        assert env.alerts.data_failed == [([_first_target(data)], "running")]


def test_restart_after_a_recreate_stops_the_key_it_really_made(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rollback's stop on the arrival node must reach the new containers before the origin
    starts: with the expected key it would find nothing there and both nodes would run."""

    def other_key(op: pb.Operation) -> pb.OperationResult | None:
        result = default_answer(op)
        assert result is not None
        result.restore_stack_recreate.stack_key = "compose:example-made"
        return result

    broken = Interrupted(env, monkeypatch, "restore.stack.recreate", crash=True)
    with ExitStack() as stack:
        a, b, rid = _full_stack(env, stack, {}, {"restore.stack.recreate": other_key})
        broken.restart([a, b])
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "failed", body["steps"]
        [stop] = b.of_type("stack.stop")
        assert stop.stack_stop.stack_key == "compose:example-made"
        assert len(a.of_type("stack.start")) == 1
        assert len(b.of_type("restore.stack.recreate")) == 1
