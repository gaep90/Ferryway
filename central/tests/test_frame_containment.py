# ruff: noqa: F811  (the backup tests' fixtures are imported by name)
"""An exception while handling one agent frame stays with that frame: the connection goes on,
the frame is handled again when the agent would not repeat it, and an operation whose result
cannot be stored ends ``unknown``, never running for ever. Every value is invented."""

import logging
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import OperationalError

from ferryway_central.channel import contain
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.agents import EnrolledNode, send, wait_until
from tests.stage6 import (
    SNAP_1,
    agent_session,
    backup_result,
    call,
    expect_body,
    log_lines,
    next_body,
    runtime_of,
    serve_until_backup,
)
from tests.test_backup import Env, accept, c, env, node, setup_node  # noqa: F401  (fixtures)

SECRET = "test-only-content-of-the-frame"  # noqa: S105 - fake test value


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contain, "RETRY_DELAYS", (0.05, 0.05, 0.05))
    monkeypatch.setattr(contain, "RETRY_LAST", 0.1)


class Failing:
    """An async method that raises until ``open`` is set; the text of the error holds what the
    frame carried."""

    def __init__(self, real: Any, error: Exception | None = None) -> None:
        self.real, self.calls, self.open = real, 0, False
        self.error = error or RuntimeError(SECRET)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if not self.open:
            raise self.error
        return await self.real(*args, **kwargs)


def _connection(env: Env, node: EnrolledNode) -> Any:
    return runtime_of(env.client).channels.get(UUID(node.node_id))


def test_a_result_that_fails_once_is_stored_without_a_reconnection(
    env: Env, node: EnrolledNode, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """SQLite's write gate timing out under load is the case seen in the suites."""
    backups = runtime_of(env.client).backups
    assert backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
        conn = _connection(env, node)
        failing = Failing(
            backups._apply_result, OperationalError(SECRET, {}, Exception("database is locked"))
        )
        monkeypatch.setattr(backups, "_apply_result", failing)
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        wait_until(lambda: failing.calls >= 1)
        failing.open = True
        assert expect_body(ws, "backup_result_ack").backup_result_ack.operation_id == op_id
        env.wait_state(op_id, "succeeded")
        assert _connection(env, node) is conn and not conn.closing
        wait_until(lambda: not conn.retrying)
    text = caplog.text
    assert SECRET not in text
    assert f"operation_result of operation {op_id} not handled: OperationalError" in text


def test_a_result_that_always_fails_leaves_the_outcome_unknown(
    env: Env, node: EnrolledNode, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The operation becomes ``unknown`` (an administrator can close it) while everything else
    on the connection goes on; the node's next Resync closes it with the real outcome."""
    backups = runtime_of(env.client).backups
    assert backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
        failing = Failing(backups._apply_result)
        monkeypatch.setattr(backups, "_apply_result", failing)
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        body = env.wait_state(op_id, "unknown")
        assert body["detail"] == "result_not_stored"
        # Other frames of the node are still handled, on the same connection.
        send(ws, log_lines(op_id, 1, 2))
        assert expect_body(ws, "log_ack").log_ack.seq == 2
        r = env.client.post(f"/api/v1/nodes/{node.node_id}/inventory")
        assert r.status_code == 202, r.text
        while next_body(ws).WhichOneof("body") != "operation":
            pass
    failing.open = True
    entry = pb.JournalEntry(
        operation_id=op_id,
        type="backup",
        state="finished",
        outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
        backup=backup_result(op_id).backup,
    )
    with agent_session(env.agent, node, entry):
        body = env.wait_state(op_id, "succeeded")
        assert body["copy"]["data_snapshot_id"] == SNAP_1
    assert SECRET not in caplog.text


def test_a_bad_resync_entry_does_not_keep_the_node_back(
    env: Env, node: EnrolledNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry is handled again on its own; the queue starts at once."""
    backups = runtime_of(env.client).backups
    assert backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        old = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(old, "running")
    env.wait_state(old, "unknown")
    failing = Failing(backups._resync_entry)
    monkeypatch.setattr(backups, "_resync_entry", failing)
    entry = pb.JournalEntry(operation_id=old, type="backup", state="running")
    with agent_session(env.agent, node, entry):
        wait_until(lambda: failing.calls >= 1)
        conn = _connection(env, node)
        wait_until(lambda: backups._ready_conn(conn.node_id) is conn)
        assert env.op(old)["state"] == "unknown"
        failing.open = True
        env.wait_state(old, "running")


def test_a_service_that_cannot_read_the_resync_tries_again(
    env: Env, node: EnrolledNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without its Resync a service sends nothing to the node: it must not wait for the next
    connection. The other services are not affected."""
    runtime = runtime_of(env.client)
    backups, restores = runtime.backups, runtime.restores
    assert backups is not None and restores is not None
    failing = Failing(backups.on_resync)
    monkeypatch.setattr(backups, "on_resync", failing)
    with agent_session(env.agent, node) as (ws, _):
        wait_until(lambda: failing.calls >= 1)
        conn = _connection(env, node)
        wait_until(lambda: restores.ready_conn(conn.node_id) is conn)
        assert backups._ready_conn(conn.node_id) is None
        failing.open = True
        wait_until(lambda: backups._ready_conn(conn.node_id) is conn)
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        assert serve_until_backup(ws).operation_id == op_id


def test_frames_the_agent_repeats_are_only_logged(
    env: Env,
    node: EnrolledNode,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = runtime_of(env.client)
    assert runtime.ops is not None
    with agent_session(env.agent, node) as (ws, _):
        failing = Failing(runtime.ops.on_inventory)
        monkeypatch.setattr(runtime.ops, "on_inventory", failing)
        inv = fx.default_inventory()
        send(ws, pb.Frame(inventory=inv))
        wait_until(lambda: failing.calls == 1)
        conn = _connection(env, node)
        assert not conn.retrying
        failing.open = True
        send(ws, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-again")))
        wait_until(lambda: len(env.client.get("/api/v1/stacks").json()) >= 2)
        assert _connection(env, node) is conn
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("inventory not handled: RuntimeError" in r.getMessage() for r in errors)
    assert SECRET not in caplog.text


def test_the_retries_end_with_the_connection(
    env: Env, node: EnrolledNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(contain, "RETRY_DELAYS", (3600.0,))
    backups = runtime_of(env.client).backups
    assert backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
        failing = Failing(backups._apply_result)
        monkeypatch.setattr(backups, "_apply_result", failing)
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        conn = _connection(env, node)
        wait_until(lambda: bool(conn.retrying))
    wait_until(lambda: not conn.retrying)
    env.wait_state(op_id, "unknown")


def test_an_outcome_is_made_unknown_only_for_its_own_node(env: Env, node: EnrolledNode) -> None:
    ops = runtime_of(env.client).ops
    assert ops is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
        call(env.client, ops.outcome_unknown, uuid4(), UUID(op_id))
        assert env.op(op_id)["state"] == "running"
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        call(env.client, ops.outcome_unknown, UUID(node.node_id), UUID(op_id))
        assert env.op(op_id)["state"] == "succeeded"
