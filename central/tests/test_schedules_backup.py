"""Backup rounds (stage 8) through the real application, stage 6 service and a fake agent over
the channel: "run now" hands the stack over while the stage 6 pump is already dispatching it
(the owner is found as the item being handed over), the backup is sent with the round's id and
copy kind, the result closes the run as succeeded, the success ping goes out once and the
run item carries the downtime of the copy."""

from typing import Any
from uuid import UUID

from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.schedule.alerting import PingOutcome
from tests.agents import EnrolledNode, send, wait_until
from tests.stage6 import (
    DEST_ID,
    agent_session,
    backup_result,
    expect_body,
    runtime_of,
    serve_until_backup,
)
from tests.test_backup import Env, accept, c, env, node, setup_node

__all__ = ["c", "env", "node"]  # pytest fixtures used here

SUCCESS = "https://monitor.example.test/api/push/round-ok-example"


class Pinger:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, bool]] = []

    async def __call__(
        self, success_url: str | None, failure_url: str | None, *, succeeded: bool
    ) -> PingOutcome:
        self.calls.append((success_url if succeeded else failure_url, succeeded))
        return PingOutcome(True, True, 1)


def test_run_now_backs_up_through_stage_6(env: Env, node: EnrolledNode) -> None:
    pinger = Pinger()
    runtime_of(env.client).round_ping = pinger
    with agent_session(env.agent, node) as (ws, _welcome):
        setup_node(env, ws)
        stack_id = env.stacks["compose:example"]["id"]
        r = env.client.post(
            "/api/v1/schedules",
            json={
                "name": "nightly-example",
                "time": "02:30",
                "weekdays": [0],
                "stack_ids": [stack_id],
                "ping_success_url": SUCCESS,
            },
        )
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        r = env.client.post(f"/api/v1/schedules/{sid}/run")
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]

        op = serve_until_backup(ws, timeout=15.0)
        body = env.op(op.operation_id)
        assert body["state"] == "sent"
        accept(ws, op)
        send(ws, pb.Frame(operation_result=backup_result(op.operation_id)))
        ack = expect_body(ws, "backup_result_ack").backup_result_ack
        assert ack.operation_id == op.operation_id
        env.wait_state(op.operation_id, "succeeded")

        run: dict[str, Any] = {}

        def finished() -> bool:
            nonlocal run
            run = env.client.get(f"/api/v1/schedule-runs/{run_id}").json()
            return bool(run["status"] != "running" and run["ping_status"] != "pending")

        wait_until(finished, 20.0)
    assert run["status"] == "succeeded"
    (item,) = run["items"]
    assert (item["state"], item["operation_id"], item["downtime_s"]) == (
        "succeeded",
        op.operation_id,
        25,
    )
    assert run["ping_status"] == "sent"
    assert pinger.calls == [(SUCCESS, True)]
    from sqlalchemy import select

    from ferryway_central.db.models import Operation

    (row,) = env.rows(select(Operation).where(Operation.type == "backup"))
    assert (str(row.schedule_id), row.copy_kind) == (sid, "manual")


def test_round_with_nothing_to_copy_succeeds_through_stage_6(env: Env, node: EnrolledNode) -> None:
    """Owner decision of 11 Dec, end to end: a round whose stack has nothing to copy goes
    through the stage 6 start and preparation, gets a definition-only copy written by the
    central (no backup frame reaches the node), succeeds and sends the success heartbeat."""
    from sqlalchemy import select

    from ferryway_central.db.models_operations import BackupCopy
    from tests.test_backup import exclude_all_data, serve_reads_until

    pinger = Pinger()
    runtime_of(env.client).round_ping = pinger
    key = "container:tool-example"
    with agent_session(env.agent, node) as (ws, _welcome):
        setup_node(env, ws)
        exclude_all_data(env, key)
        r = env.client.post(
            "/api/v1/schedules",
            json={
                "name": "nightly-example",
                "time": "02:30",
                "weekdays": [0],
                "stack_ids": [env.stacks[key]["id"]],
                "ping_success_url": SUCCESS,
            },
        )
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        r = env.client.post(f"/api/v1/schedules/{sid}/run")
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]

        def op_id() -> str | None:
            run = env.client.get(f"/api/v1/schedule-runs/{run_id}").json()
            return run["items"][0]["operation_id"] if run["items"] else None

        wait_until(lambda: op_id() is not None, 15.0)
        oid = op_id()
        assert oid is not None
        serve_reads_until(env, ws, oid, "succeeded")
        run: dict[str, Any] = {}

        def finished() -> bool:
            nonlocal run
            run = env.client.get(f"/api/v1/schedule-runs/{run_id}").json()
            return bool(run["status"] != "running" and run["ping_status"] != "pending")

        wait_until(finished, 20.0)
    assert run["status"] == "succeeded"
    (item,) = run["items"]
    assert item["state"] == "succeeded"
    assert pinger.calls == [(SUCCESS, True)]
    (copy,) = env.rows(select(BackupCopy))
    assert copy.definition_only is True and str(copy.operation_id) == oid


def test_the_schedule_sends_the_copy_to_its_destination(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _welcome):
        setup_node(env, ws)
        stack_id = env.stacks["compose:example"]["id"]
        # The stage 6 stand-in creates its destination with the first repository.
        assert env.client.portal is not None
        env.client.portal.call(env.storage.repository_for, UUID(stack_id))
        body = {
            "name": "nightly-example",
            "time": "02:30",
            "weekdays": [0],
            "stack_ids": [stack_id],
            "destination_id": str(DEST_ID),
        }
        r = env.client.post("/api/v1/schedules", json=body)
        assert r.status_code == 201, r.text
        r = env.client.post(f"/api/v1/schedules/{r.json()['id']}/run")
        assert r.status_code == 202, r.text
        op = serve_until_backup(ws, timeout=15.0)
        accept(ws, op)
        send(ws, pb.Frame(operation_result=backup_result(op.operation_id)))
        expect_body(ws, "backup_result_ack")
        env.wait_state(op.operation_id, "succeeded")
    assert env.storage.asked[-1] == DEST_ID
