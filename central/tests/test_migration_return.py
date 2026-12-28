# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
""" "Back to the old node" with the data written on the new node (owner decision of 17 Dec), its
way back when a step fails, and the ways out when the new node is lost: at every point the stack
runs on one node at most. Fake agents over the channel; every value is invented."""

from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.channel import handler
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Node, NodeInventory, Operation, Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_restore import StackKeyClaim, StackNodeHistory
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.agents import send, wait_until
from tests.helpers import step_up
from tests.migration_fixtures import copy_answer, snap
from tests.migration_seed import BIND, FINAL_SNAPSHOT, KEY, POLICIES, STOPPED, VOLUME, lose, seed
from tests.restore_fixtures import default_answer
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    c,
    env,
    post_pumping,
    pump,
    stopped_inventory,
)

URL = "/api/v1/migrations"


def go_back(env: Env, mid: str, **body: Any) -> Any:
    env.c.advance(seconds=31)
    return env.client.post(
        f"{URL}/{mid}/return",
        json={"name": "example", **body},
        headers=step_up(env.c, env.admin.secret),
    )


def order(env: Env, n: Nodes, mid: str) -> list[str]:
    """The operations of the return, oldest first, each with its node (``a`` old, ``b`` new)."""
    names = {n.na.node_id: "a", n.nb.node_id: "b"}
    stretches = select(Operation).where(Operation.type == "migration.return")
    parents = {o.id for o in env.rows(stretches)}
    rows = env.rows(
        select(Operation)
        .where(Operation.migration_id == UUID(mid), Operation.parent_id.in_(parents))
        .order_by(Operation.created_at, Operation.id)
    )
    return [f"{names[str(o.node_id)]}:{o.type}" for o in rows]


def open_claims(env: Env) -> list[tuple[str, str]]:
    rows = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
    return sorted((str(r.node_id), r.kind) for r in rows)


def where(env: Env) -> str:
    [row] = env.rows(select(Stack).where(Stack.key == KEY))
    return str(row.node_id)


def failed(**typed: Any) -> pb.OperationResult:
    return pb.OperationResult(outcome=pb.OPERATION_OUTCOME_FAILED, **typed)


def copy_fails(op: pb.Operation) -> pb.OperationResult:
    return failed(
        migration_copy=pb.MigrationCopyResult(
            failure=pb.MIGRATION_FAILURE_COPY,
            copy=pb.BackupResult(failure=pb.BACKUP_FAILURE_COPY),
        )
    )


def data_fails(op: pb.Operation) -> pb.OperationResult:
    return failed(restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC))


def test_the_return_brings_the_data_back(env: Env) -> None:
    """F8, F30: the new node is stopped before the copy, the copy is restored over the old data,
    then the old stack starts; nothing of the new node is removed."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n)
        assert env.get(mid)["can"]["return"]
        r = go_back(env, mid)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "returned", 40)
        assert order(env, n, mid) == [
            "b:stack.stop",
            "b:migration.copy",
            "a:restore.data",
            "a:stack.start",
        ]
        [stop] = n.b.of_type("stack.stop")
        assert stop.stack_stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE
        assert stop.stack_stop.set_restart_policy_no
        [copy] = n.b.of_type("migration.copy")
        assert copy.migration_copy.mode == pb.MIGRATION_COPY_MODE_FINAL
        assert copy.migration_copy.hold_operation_id == stop.operation_id
        assert copy.migration_copy.backup.stack_key == KEY
        assert list(copy.migration_copy.backup.volumes) == [VOLUME]
        assert list(copy.migration_copy.backup.binds) == [BIND]
        assert copy.migration_copy.backup.downtime_limit_s > 0
        [data] = n.a.of_type("restore.data")
        assert data.restore_data.snapshot_id == snap("copy" + copy.operation_id)
        assert data.restore_data.stack_key == KEY, "the held old stack's own volumes"
        assert [(i.source, i.target, i.overwrite_nonempty) for i in data.restore_data.items] == [
            (VOLUME, VOLUME, True),
            (BIND, "", True),
        ]
        [start] = n.a.of_type("stack.start")
        [row] = env.rows(select(StackMigration))
        assert start.stack_start.mode == pb.STACK_START_MODE_HELD
        assert start.stack_start.restore_restart_policy
        assert [p.container for p in start.stack_start.policies] == [
            p["container"] for p in POLICIES
        ]
        assert not n.b.of_type("stack.remove") and not n.b.of_type("backup")
        body = env.get(mid)
        assert body["origin_data"] == "returned" and body["origin_healthy"] is True
        assert body["return_copy"]["copy_id"] == (row.result or {})["return_copy_id"]
        assert where(env) == n.na.node_id and open_claims(env) == [(n.nb.node_id, "remnant")]
        assert body["can"]["remove_prepared"]


def test_the_return_without_the_data(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n)
        r = go_back(env, mid, copy_first=False)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "returned", 40)
        assert order(env, n, mid) == ["b:stack.stop", "a:stack.start"]
        body = env.get(mid)
        assert body["origin_data"] is None and body["return_copy"] is None
        steps = {s["name"]: s["state"] for s in body["steps"]}
        assert steps["copy"] == steps["data"] == "skipped" and steps["start_old"] == "done"


@pytest.mark.parametrize("complete", [None, False], ids=["failed", "incomplete"])
def test_a_failed_copy_starts_the_new_node_again(env: Env, complete: bool | None) -> None:
    def answer(op: pb.Operation) -> pb.OperationResult:
        if complete is None:
            return copy_fails(op)
        out = copy_answer(op)
        out.migration_copy.copy.complete = False
        return out

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"migration.copy": answer})
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        body = env.get(mid)
        assert body["failure_reason"] == "return_copy_failed" and body["failure_step"] == "copy"
        assert order(env, n, mid) == ["b:stack.stop", "b:migration.copy", "b:stack.start"]
        [stop], [start] = n.b.of_type("stack.stop"), n.b.of_type("stack.start")
        assert start.stack_start.hold_operation_id == stop.operation_id
        assert start.stack_start.restore_restart_policy
        assert list(start.stack_start.containers) == STOPPED
        assert body["arrival_healthy"] is True and body["origin_data"] is None
        assert body["can"]["return"] and body["can"]["confirm"] and not body["can"]["start_new"]
        # The old node's originals are still those of the switch, not the new node's.
        [row] = env.rows(select(StackMigration))
        assert row.stopped_containers == STOPPED and row.previous_policies == POLICIES
        assert where(env) == n.nb.node_id and open_claims(env) == [(n.na.node_id, "remnant")]


def test_a_failed_restore_starts_the_new_node_again_and_marks_the_old_data(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"restore.data": data_fails})
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        body = env.get(mid)
        assert body["failure_reason"] == "return_data_failed" and body["origin_data"] == "partial"
        assert not n.a.of_type("stack.start") and len(n.b.of_type("stack.start")) == 1
        # Half of one state and half of another: the old node may not start with it.
        r = go_back(env, mid, copy_first=False)
        assert r.status_code == 409 and r.json()["code"] == "origin_data_partial", r.text
        n.a.answers["restore.data"] = default_answer
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "returned", 40)
        assert env.get(mid)["origin_data"] == "returned"


def test_a_start_that_never_reached_the_old_node_goes_back(env: Env) -> None:
    """The old node refuses the start (nothing ran there): the identity goes back to the new
    node, which starts again; one claim is open at every point."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        n.a.reject = {"stack.start"}
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        body = env.get(mid)
        assert body["failure_reason"] == "origin_start_failed", body
        assert order(env, n, mid)[-1] == "b:stack.start"
        assert where(env) == n.nb.node_id and open_claims(env) == [(n.na.node_id, "remnant")]
        reasons = [(str(h.to_node_id), h.reason) for h in env.rows(select(StackNodeHistory))]
        assert sorted(reasons) == sorted(
            [(n.na.node_id, "migration_return"), (n.nb.node_id, "migration")]
        )


def test_an_unhealthy_start_on_the_old_node_can_be_repeated(env: Env) -> None:
    """F6, F34: the page offers "Start on the old node" also after the return ended."""

    def unhealthy(op: pb.Operation) -> pb.OperationResult:
        return failed(
            stack_start=pb.StackStartResult(failure=pb.STACK_FAILURE_NOT_HEALTHY, healthy=False)
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, a={"stack.start": unhealthy})
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "returned", 40)
        body = env.get(mid)
        assert body["origin_healthy"] is False and body["failure_reason"] == "origin_not_healthy"
        assert ("not_restarted", "return_not_healthy") in env.alerts.events
        assert not n.b.of_type("stack.start"), "the old node may be running it"
        assert body["can"]["start_origin"]
        n.a.answers["stack.start"] = default_answer
        n.b.inventory = stopped_inventory("inv-b-held")
        env.c.advance(seconds=31)
        r = post_pumping(env, n.agents, f"{URL}/{mid}/start-origin", {"name": "example"})
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.get(mid)["origin_healthy"] is True, 20)
        body = env.get(mid)
        assert body["state"] == "returned" and body["failure_reason"] is None
        assert not body["can"]["start_origin"] and ("restarted", "") in env.alerts.events


def test_a_stop_without_an_outcome_leaves_a_way_to_start_again(env: Env) -> None:
    """F5: the stop on the new node was closed by an administrator. The stack may be down on
    both nodes: an alert, and "Start on the new node" with the possible hold."""
    with ExitStack() as stack:
        n = Nodes(env, stack, b={"stack.stop": lambda op: None})
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: bool(n.b.of_type("stack.stop")), 40)
        stop = UUID(n.b.of_type("stack.stop")[0].operation_id)
        wait_until(
            lambda: env.rows(select(Operation).where(Operation.id == stop))[0].status == "running",
            10,
        )
        migrations = runtime_of(env.client).migrations
        assert migrations is not None
        call(env.client, migrations.to_unknown, [stop], "node_silent")
        env.c.advance(seconds=31)
        r = env.client.post(
            f"{URL}/{mid}/children/{stop}/close",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 20)
        body = env.get(mid)
        assert body["failure_reason"] == "return_stop_unknown"
        assert ("not_restarted", "return_stop_unknown") in env.alerts.events
        assert body["arrival_healthy"] is False and body["can"]["start_new"]
        assert not n.a.of_type("stack.start") and not n.a.of_type("restore.data")
        env.c.advance(seconds=31)
        r = post_pumping(env, n.agents, f"{URL}/{mid}/start-new", {"name": "example"})
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.get(mid)["arrival_healthy"] is True, 20)
        [start] = n.b.of_type("stack.start")
        assert start.stack_start.hold_operation_id == str(stop)
        assert list(start.stack_start.containers), "by name when the hold is not there"
        body = env.get(mid)
        assert body["failure_reason"] is None and not body["can"]["start_new"]
        assert ("restarted", "") in env.alerts.events


def test_a_held_stop_that_failed_partway_goes_back(env: Env) -> None:
    """F5: the stop answers "failed" but the stack is held: it is started again."""

    def partway(op: pb.Operation) -> pb.OperationResult:
        return failed(
            stack_stop=pb.StackStopResult(
                failure=pb.STACK_FAILURE_POLICY, held=True, stopped=["example-app-1"]
            )
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"stack.stop": partway})
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        assert env.get(mid)["failure_reason"] == "return_stop_failed"
        assert order(env, n, mid) == ["b:stack.stop", "b:stack.start"]


def test_a_frame_on_its_way_does_not_bring_a_lost_node_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tests' lost node keeps its connection: a frame of it that is handled only now must not
    count as seen (it did when the last write was older than ``LAST_SEEN_FLUSH``)."""
    monkeypatch.setattr(handler, "LAST_SEEN_FLUSH", timedelta(0))
    with ExitStack() as stack:
        n = Nodes(env, stack)
        seed(env, n)
        lose(env, monkeypatch, n.nb.node_id)
        send(n.wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-b-late")))
        late = select(NodeInventory.node_id).where(NodeInventory.inventory_id == "inv-b-late")
        wait_until(lambda: bool(env.rows(late)))
        [seen] = env.rows(select(Node.last_seen_at).where(Node.id == UUID(n.nb.node_id)))
        assert utcnow() - seen > timedelta(days=1)


def test_the_new_node_is_lost(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """F29: the only live copy of the stack was on a node that is gone. The old node starts
    with the data of the switch; the lost node is stopped when it comes back."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n)
        r = go_back(env, mid, arrival_lost=True)
        assert r.status_code == 409 and r.json()["code"] == "arrival_not_lost", r.text
        away = lose(env, monkeypatch, n.nb.node_id)
        body = env.get(mid)
        assert body["can"]["return_lost"] and not body["can"]["return"], body["can"]
        r = go_back(env, mid)
        assert r.status_code == 409 and r.json()["code"] == "arrival_unreachable", r.text
        r = go_back(env, mid, arrival_lost=True)
        assert r.status_code == 202, r.text
        pump([n.a], lambda: env.state(mid) == "returned", 40)
        assert order(env, n, mid) == ["a:stack.start"]
        assert where(env) == n.na.node_id
        [claim] = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert (str(claim.node_id), claim.kind, claim.origin_unreachable) == (
            n.nb.node_id,
            "remnant",
            True,
        )
        # The node comes back with the stack running: it is stopped there.
        away.clear()
        send(n.wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-b-back")))
        pump(n.agents, lambda: bool(n.b.of_type("stack.stop")), 20)
        assert n.b.of_type("stack.stop")[0].stack_stop.set_restart_policy_no


def test_the_new_node_is_lost_after_a_partial_restore(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old data are half overwritten: written again from the return's copy, then started."""
    with ExitStack() as stack:
        n = Nodes(env, stack, a={"restore.data": data_fails})
        mid = seed(env, n)
        assert go_back(env, mid).status_code == 202
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        lose(env, monkeypatch, n.nb.node_id)
        n.a.answers["restore.data"] = default_answer
        assert go_back(env, mid, arrival_lost=True).status_code == 202
        pump([n.a], lambda: env.state(mid) == "returned", 40)
        [copy] = n.b.of_type("migration.copy")
        last = n.a.of_type("restore.data")[-1].restore_data
        assert last.snapshot_id == snap("copy" + copy.operation_id) != FINAL_SNAPSHOT
        assert env.get(mid)["origin_data"] == "returned"


def test_the_new_node_is_lost_while_stopped_on_both(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F29 from ``rollback_failed``: the start on the old node no longer needs an answer of a
    node that is gone; what may have been created there is stopped when it comes back."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(
            env, n, "rollback_failed", failure_reason="rollback_blocked", failure_step="recreate"
        )
        url = f"{URL}/{mid}/start-origin"
        r = post_pumping(env, n.agents, url, {"name": "example", "arrival_lost": True})
        assert r.status_code == 409 and r.json()["code"] == "arrival_not_lost", r.text
        away = lose(env, monkeypatch, n.nb.node_id)
        assert env.get(mid)["can"]["start_origin_lost"]
        env.c.advance(seconds=31)
        r = post_pumping(env, [n.a], url, {"name": "example", "arrival_lost": True})
        assert r.status_code == 202, r.text
        pump([n.a], lambda: env.state(mid) == "rolled_back", 20)
        assert open_claims(env) == [(n.nb.node_id, "remnant")]
        away.clear()
        send(n.wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-b-back")))
        pump(n.agents, lambda: bool(n.b.of_type("stack.stop")), 20)


def test_another_stack_row_on_the_old_node_refuses_the_return(env: Env) -> None:
    """F27: the return used to stop the new node and then hang on the unique key."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n)
        runtime = runtime_of(env.client)

        async def other() -> None:
            async with runtime.session_factory() as db:
                mine = await db.scalar(select(Stack).where(Stack.key == KEY))
                assert mine is not None
                db.add(
                    Stack(
                        node_id=UUID(n.na.node_id),
                        key=KEY,
                        name="example",
                        kind=mine.kind,
                        first_seen_at=mine.first_seen_at,
                        last_seen_at=mine.last_seen_at,
                        max_downtime_minutes=60,
                        health_timeout_minutes=5,
                    )
                )
                await db.commit()

        call(env.client, other)
        r = go_back(env, mid)
        assert r.status_code == 409 and r.json()["code"] == "origin_key_taken", r.text
        assert not n.b.of_type("stack.stop")
