"""Automatic agent updates (phase 3), central side: which agents, one node at a time, what
stops the others, alerts, the version that connects decides. Fake agents over the channel;
every value is invented."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from starlette.testclient import WebSocketTestSession

import ferryway_central
from ferryway_central.agentupdate.service import is_older, parse_version
from ferryway_central.db.models import Operation
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_operations import ResourceLock
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests.agents import EnrolledNode, add_node, channel, connect, recv, send, wait_until
from tests.helpers import CSRF, enrol_user, install_clock, other_client, step_up
from tests.stage6 import call, resync, runtime_of
from tests.test_restores import OBSERVER_PASSWORD, Env, env  # noqa: F401

NEW, OLD = "1.1.0", "1.0.0"


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(ferryway_central, "__version__", NEW)
    return install_clock(monkeypatch)


@contextmanager
def agent(
    env: Env,  # noqa: F811
    node: EnrolledNode,
    version: str = OLD,
    types: tuple[str, ...] = ("agent.update",),
    engine: str = "",
) -> Iterator[WebSocketTestSession]:
    with channel(env.agent, node.fingerprint) as ws:
        connect(
            ws,
            agent_version=version,
            operation_types=list(types),
            docker_engine_id=engine or node.name,
        )
        resync(ws)
        service = runtime_of(env.client).agent_updates
        assert service is not None
        wait_until(lambda: service.ready_conn(UUID(node.node_id)) is not None)
        yield ws


def sweep(env: Env, after: timedelta = timedelta(0)) -> None:  # noqa: F811
    service = runtime_of(env.client).agent_updates
    assert service is not None
    call(env.client, service.sweep, env.c.now + after)  # the clock itself would end the session


def ops(env: Env) -> list[Operation]:  # noqa: F811
    query = select(Operation).where(Operation.type == "agent.update")
    return env.rows(query.order_by(Operation.id))


def update_frame(ws: WebSocketTestSession) -> pb.Operation:
    while True:
        frame = recv(ws)
        assert isinstance(frame, pb.Frame), frame
        if frame.WhichOneof("body") == "operation" and frame.operation.type == "agent.update":
            return frame.operation


def answer(
    ws: WebSocketTestSession, op_id: str, failure: Any = pb.AGENT_UPDATE_FAILURE_NONE
) -> None:
    good = failure == pb.AGENT_UPDATE_FAILURE_NONE
    send(ws, pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op_id)))
    send(
        ws,
        pb.Frame(
            operation_result=pb.OperationResult(
                operation_id=op_id,
                outcome=pb.OPERATION_OUTCOME_SUCCEEDED if good else pb.OPERATION_OUTCOME_FAILED,
                agent_update=pb.AgentUpdateResult(failure=failure),
            )
        ),
    )


def ended(env: Env, n: int = 0) -> Operation:  # noqa: F811
    wait_until(lambda: ops(env)[n].status in ("succeeded", "failed"))
    return ops(env)[n]


def shown(env: Env, node: EnrolledNode) -> Any:  # noqa: F811
    r = env.client.get(f"/api/v1/nodes/{node.node_id}")
    assert r.status_code == 200, r.text
    return r.json()["agent_update"]


def open_alerts(env: Env) -> list[Alert]:  # noqa: F811
    return env.rows(select(Alert).where(Alert.event == "agent_outdated", Alert.status == "open"))


def test_versions() -> None:
    assert is_older("0.2.0", "0.10.0") and is_older("1.0.0-rc.1", "1.0.0")
    assert not is_older("1.0.0", "1.0.0") and not is_older("1.1.0", "1.0.0")
    # Development builds and other text are never updated.
    assert not is_older("0.0.0-dev", "1.0.0") and not is_older(None, "1.0.0")
    assert not is_older("1.0.0", "0.0.0") and parse_version("latest") is None


def test_updates_by_itself_and_ends_with_the_new_agent(env: Env) -> None:  # noqa: F811
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent(env, node) as ws:
        assert shown(env, node)["state"] == "waiting"
        sweep(env)
        op = update_frame(ws)
        assert op.agent_update.image
        assert shown(env, node) == {
            "state": "updating",
            "reason": None,
            "retry_at": None,
            "version": NEW,
        }
        send(ws, pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op.operation_id)))
        wait_until(lambda: ops(env)[0].status == "running")
    # The old container is gone; the node stays locked until the new agent speaks.
    assert env.rows(select(ResourceLock))
    with channel(env.agent, node.fingerprint) as ws:
        connect(ws, agent_version=NEW, operation_types=["agent.update"])
        entry = pb.JournalEntry(
            operation_id=op.operation_id,
            type="agent.update",
            state="finished",
            outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
            restore_result=pb.OperationResult(
                operation_id=op.operation_id,
                outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                agent_update=pb.AgentUpdateResult(failure=pb.AGENT_UPDATE_FAILURE_NONE),
            ),
        )
        send(ws, pb.Frame(resync=pb.Resync(entries=[entry])))
        assert ended(env).status == "succeeded"
        assert shown(env, node) is None
        assert not env.rows(select(ResourceLock))
        sweep(env, timedelta(hours=2))
        assert len(ops(env)) == 1 and not open_alerts(env)


def test_one_at_a_time_and_a_bad_agent_stops_the_others(env: Env) -> None:  # noqa: F811
    a = add_node(env.client, env.agent, env.c, env.admin, "node-a")
    b = add_node(env.client, env.agent, env.c, env.admin, "node-b")
    with agent(env, a) as wa, agent(env, b):
        sweep(env)
        op = update_frame(wa)
        sweep(env)
        assert len(ops(env)) == 1  # one node at a time
        answer(wa, op.operation_id, pb.AGENT_UPDATE_FAILURE_NOT_CONNECTED)
        assert ended(env).failure_reason == "not_connected"
        sweep(env, timedelta(hours=5))
        assert len(ops(env)) == 1
        assert shown(env, a)["state"] == "failed" and shown(env, b)["state"] == "waiting"
        assert [x.node_id for x in open_alerts(env)] == [ops(env)[0].node_id]
        # By hand it can be tried again, and a success lets the others go on.
        r = env.client.post(f"/api/v1/nodes/{a.node_id}/update-agent")
        assert r.status_code == 202, r.text
        assert update_frame(wa).operation_id == r.json()["operation_id"]


def test_a_node_only_problem_lets_the_others_go_on(env: Env) -> None:  # noqa: F811
    a = add_node(env.client, env.agent, env.c, env.admin, "node-a")
    b = add_node(env.client, env.agent, env.c, env.admin, "node-b")
    with agent(env, a) as wa, agent(env, b) as wb:
        sweep(env)
        answer(wa, update_frame(wa).operation_id, pb.AGENT_UPDATE_FAILURE_OTHER_REPOSITORY)
        ended(env)
        sweep(env)
        update_frame(wb)


def test_a_passing_problem_is_tried_again_without_an_alert(env: Env) -> None:  # noqa: F811
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent(env, node) as ws:
        sweep(env)
        answer(ws, update_frame(ws).operation_id, pb.AGENT_UPDATE_FAILURE_STACK_HELD)
        ended(env)
        sweep(env, timedelta(minutes=5))
        assert len(ops(env)) == 1 and not open_alerts(env)
        sweep(env, timedelta(minutes=16))
        assert len(ops(env)) == 2


def test_the_version_that_connects_decides(env: Env) -> None:  # noqa: F811
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent(env, node) as ws:
        sweep(env)
        # Done, says the agent, but it is still the old version: the image is not the right one.
        answer(ws, update_frame(ws).operation_id)
        wait_until(lambda: ops(env)[0].status == "failed")
        assert ops(env)[0].failure_reason == "wrong_version"
        sweep(env)
        assert len(ops(env)) == 1 and len(open_alerts(env)) == 1


def test_an_agent_that_does_not_know_updates_is_left_to_the_administrator(
    env: Env,  # noqa: F811
) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent(env, node, types=("restore.test",)):
        sweep(env)
        assert not ops(env) and shown(env, node)["state"] == "by_hand"
        assert len(open_alerts(env)) == 1
        r = env.client.post(f"/api/v1/nodes/{node.node_id}/update-agent")
        assert r.status_code == 409 and r.json()["code"] == "agent_outdated"
    with agent(env, node, version=NEW):
        sweep(env)
        assert not open_alerts(env)
        r = env.client.post(f"/api/v1/nodes/{node.node_id}/update-agent")
        assert r.json()["code"] == "agent_up_to_date"


def test_switched_off_and_rights(env: Env) -> None:  # noqa: F811
    node = add_node(env.client, env.agent, env.c, env.admin)
    r = env.client.patch(
        "/api/v1/settings/nodes",
        json={"agent_auto_update": False},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200 and r.json()["agent_auto_update"] is False
    with agent(env, node):
        sweep(env)
        assert not ops(env) and len(open_alerts(env)) == 1
        user = {"username": "observer-example", "password": OBSERVER_PASSWORD, "role": "observer"}
        r = env.client.post("/api/v1/users", json=user, headers=step_up(env.c, env.admin.secret))
        assert r.status_code == 201, r.text
        with other_client(env.client, headers=CSRF) as browser:
            enrol_user(browser, env.c, "observer-example", OBSERVER_PASSWORD)
            r = browser.post(f"/api/v1/nodes/{node.node_id}/update-agent")
            assert r.status_code == 403
        assert not ops(env)


def test_two_starts_at_once_give_one_update(env: Env) -> None:  # noqa: F811
    a = add_node(env.client, env.agent, env.c, env.admin, "node-a")
    b = add_node(env.client, env.agent, env.c, env.admin, "node-b")
    service = runtime_of(env.client).agent_updates
    assert service is not None

    async def together() -> None:
        await asyncio.gather(*(service._start_automatic(env.c.now) for _ in range(6)))

    with agent(env, a), agent(env, b):
        call(env.client, together)
        assert len(ops(env)) == 1
