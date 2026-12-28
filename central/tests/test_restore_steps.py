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
from ferryway_central.db.models_restore import Restore, StackKeyClaim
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
    :meth:`restart`, as when the central stops there. ``skip``: the first operations of that
    type handled as usual. ``before``: the central stops when the step of that name is about to
    begin instead (its own operation does not exist yet)."""

    def __init__(
        self,
        env: Env,
        monkeypatch: pytest.MonkeyPatch,
        type_: str = "",
        *,
        times: int = 2,
        crash: bool = False,
        skip: int = 0,
        before: str = "",
    ) -> None:
        restores = runtime_of(env.client).restores
        assert restores is not None
        self.env, self.restores = env, restores
        self.hits: list[UUID] = []
        self.down = False
        handle, advance = restores._on_child_done, restores._advance_once
        begin = restores._next
        passed: set[UUID] = set()

        async def failing(restore_id: UUID, child: Operation) -> None:
            if child.type == type_ and len(passed - {child.id}) < skip:
                passed.add(child.id)
            elif child.type == type_ and len(self.hits) < (1 if crash else times):
                self.hits.append(child.id)
                self.down = crash
                raise RuntimeError("test-only failure")
            await handle(restore_id, child)

        async def stopped(restore_id: UUID) -> bool:
            return False if self.down else await advance(restore_id)

        async def beginning(restore_id: UUID) -> bool:
            async with restores.runtime.session_factory() as db:
                r = await db.get(Restore, restore_id)
                step = r.step if r is not None else None
            if before and step == before and not self.hits:
                self.hits.append(restore_id)
                self.down = True
                raise RuntimeError("test-only failure")
            return await begin(restore_id)

        monkeypatch.setattr(restores, "_next", beginning)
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


def _fails_once(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, when: Any = None) -> None:
    """The first call of the method (for which ``when`` holds) fails before it does anything."""
    real = getattr(owner, name)
    failed: list[bool] = []

    async def method(*args: Any, **kwargs: Any) -> Any:
        if not failed and (when is None or when(*args, **kwargs)):
            failed.append(True)
            raise RuntimeError("test-only failure")
        return await real(*args, **kwargs)

    monkeypatch.setattr(owner, name, method)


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


def test_a_stack_left_stopped_on_its_old_node_is_not_stopped_again(env: Env) -> None:
    """The central asks the old node for an inventory at the end of the restore: the stack is
    stopped there, so nothing more is sent."""
    with ExitStack() as stack:
        a, b, rid = _full_stack(env, stack, {}, {})
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", body["failure_reason"]

        def seen() -> list[dict[str, str]]:
            [claim] = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
            found: list[dict[str, str]] = (claim.detail or {}).get("containers") or []
            return found

        pump([a, b], lambda: bool(seen()))
        assert {(c["state"], c["restart_policy"]) for c in seen()} == {("exited", "no")}
        stops = env.rows(select(Operation).where(Operation.type == "stack.stop"))
        assert len(stops) == 1, [s.params for s in stops]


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


# --- the rollback of a move to another node -----------------------------------------------------


@pytest.mark.parametrize("crash", [False, True], ids=["error", "restart"])
@pytest.mark.parametrize("step", ["arrival_stop", "origin_start"])
def test_rollback_step_runs_once(
    env: Env, monkeypatch: pytest.MonkeyPatch, step: str, crash: bool
) -> None:
    """The origin starts once, and only after the stop on the arrival node."""

    def failed(op: pb.Operation) -> pb.OperationResult | None:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            detail="start",
            restore_stack_recreate=pb.RestoreStackRecreateResult(
                failure=pb.RESTORE_FAILURE_START,
                containers=[pb.RestoreContainerState(name="example-app-1")],
            ),
        )

    order: list[str] = []

    def noted(op: pb.Operation) -> pb.OperationResult | None:
        order.append(op.type)
        return default_answer(op)

    # The first stop is the origin's: the one after it is the arrival node's.
    type_, skip = ("stack.stop", 1) if step == "arrival_stop" else ("stack.start", 0)
    broken = Interrupted(env, monkeypatch, type_, crash=crash, skip=skip)
    with ExitStack() as stack:
        a, b, rid = _full_stack(
            env,
            stack,
            {"stack.start": noted},
            {"restore.stack.recreate": failed, "stack.stop": noted},
        )
        if crash:
            broken.restart([a, b])
        body = run_to_end(env, [a, b], rid)
        assert order == ["stack.stop", "stack.start"], order
        assert body["failure_reason"] == "not_healthy_rolled_back", body["steps"]
        assert len(set(broken.hits)) == 1
        assert len(a.of_type("stack.stop")) == 1 and not b.of_type("stack.start")
        assert env.alerts.kinds() == ["restarted"], env.alerts.events


# --- the beginning of a step --------------------------------------------------------------------


def test_no_volume_is_skipped_when_its_operation_could_not_be_stored(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    restores = runtime_of(env.client).restores
    assert restores is not None
    _fails_once(
        monkeypatch,
        restores,
        "create_child",
        lambda *_, **kw: kw["type_"] == "restore.volume.create",
    )
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rid = plan(
            env,
            [a],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="new_volumes",
            target_node_id=str(env.rows(select(Operation.node_id).limit(1))[0]),
        )
        r = env.client.post(f"/api/v1/restores/{rid}/start", json={})
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        made = [o.restore_volume_create.name for o in a.of_type("restore.volume.create")]
        assert sorted(made) == sorted(i["target"] for i in body["items"]), made
        assert body["run_state"] == "succeeded", body["failure_reason"]


@pytest.mark.parametrize("cancel", [False, True], ids=["goes-on", "cancelled"])
def test_a_safety_copy_already_requested_is_not_requested_again(
    env: Env, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """The backup was queued, its id not stored: the run finds it again, waits for it and, when
    cancelled meanwhile, does not end while it still works on the stack."""
    restores = runtime_of(env.client).restores
    assert restores is not None
    patch, failed = restores._patch, []

    async def failing(restore_id: UUID, **values: Any) -> None:
        if values.get("current") and not failed:
            failed.append(values["current"])
            if cancel:
                await restores.cancel(restore_id)
            raise RuntimeError("test-only failure")
        await patch(restore_id, **values)

    monkeypatch.setattr(restores, "_patch", failing)
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        [backup] = env.rows(select(Operation).where(Operation.type == "backup"))
        assert str(backup.parent_id) == str(env.rows(select(Restore.operation_id))[0])
        assert backup.status in ("succeeded", "cancelled"), backup.status
        if cancel:
            assert body["failure_reason"] == "cancelled" and not a.of_type("stack.stop")
        else:
            assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
            assert body["safety_copy_id"]


def test_nothing_is_written_after_a_cancel_whose_record_failed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run goes on to the next step, whose operation is never sent (``_child_problem``)."""
    restores = runtime_of(env.client).restores
    assert restores is not None
    _fails_once(monkeypatch, restores, "_fail_path")
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rids: list[str] = []

        def cancelled_meanwhile(op: pb.Operation) -> pb.OperationResult | None:
            r = env.client.post(f"/api/v1/restores/{rids[0]}/cancel")
            assert r.status_code == 200, r.text
            return default_answer(op)

        a.answers["stack.stop"] = cancelled_meanwhile
        rids.append(_start_in_place(env, a, copy_id))
        body = run_to_end(env, [a], rids[0])
        assert not a.of_type("restore.data"), "written after the cancel"
        assert body["run_state"] == "cancelled", body["failure_reason"]
        assert len(a.of_type("stack.start")) == 1


@pytest.mark.parametrize(
    ("before", "method"), [("data", "_fail_path"), ("volumes", "_fail")], ids=["data", "volumes"]
)
def test_nothing_goes_on_after_a_restart_whose_record_failed(
    env: Env, monkeypatch: pytest.MonkeyPatch, before: str, method: str
) -> None:
    broken = Interrupted(env, monkeypatch, before=before)
    _fails_once(monkeypatch, broken.restores, method)
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rid = _start_in_place(env, a, copy_id)
        broken.restart([a])
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "central_restarted"
        ran = [o.type for o in a.ops if o.type in ("stack.stop", "restore.data", "stack.start")]
        assert ran == (["stack.stop", "stack.start"] if before == "data" else []), ran


def test_restart_between_the_write_and_the_start_starts_the_stack(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = Interrupted(env, monkeypatch, before="start")
    with ExitStack() as stack:
        a, copy_id = _in_place(env, stack)
        rid = _start_in_place(env, a, copy_id)
        broken.restart([a])
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "central_restarted"
        assert len(a.of_type("stack.start")) == 1, f"left stopped, alerts: {env.alerts.events}"
        assert len(a.of_type("restore.data")) == 1
