"""Portainer through the API: instances (step-up, write-only key, audit), environments and
engine-ID matching, stack matching (K3 three-part rule) and the Portainer definition source,
agent installation and removal through Portainer."""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Node, PortainerInstance
from ferryway_central.operations import store
from ferryway_central.portainer import install
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests import secrets_fixtures as sx
from tests.agents import agent_client, enroll, new_csr, send, wait_until
from tests.fake_portainer import FakePortainer, endpoint, stack_record
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Admin,
    Clock,
    complete_setup,
    install_clock,
    login,
    running,
    session_of,
    settle,
    step_up,
)
from tests.stage4 import (
    accept,
    answer_reads,
    compose_result,
    connected_node,
    container_result,
    expect_operation,
    finish,
    wait_operation,
)

URL = "https://portainer.example.test:9443"


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def fake() -> FakePortainer:
    return FakePortainer.with_node()


@pytest.fixture
def env(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
    fake: FakePortainer,
) -> Iterator[tuple[TestClient, TestClient, Admin]]:
    caplog.set_level(logging.INFO)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        runtime = client.app.state.runtime  # type: ignore[attr-defined]
        runtime.portainer.transport = fake.transport
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        with agent_client(client) as agent:
            yield client, agent, admin


def rows(client: TestClient, statement: Any) -> list[Any]:
    with session_of(client) as db:
        return db(statement)


def sync(client: TestClient) -> None:
    settle(client)
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    client.portal.call(runtime.portainer.sync_all)  # type: ignore[union-attr]


def add_instance(client: TestClient, c: Clock, admin: Admin, **extra: Any) -> dict[str, Any]:
    body = {"name": "portainer-example", "url": URL, "api_key": sx.PORTAINER_KEY, **extra}
    r = client.post("/api/v1/portainer-instances", json=body, headers=step_up(c, admin.secret))
    assert r.status_code == 201, r.text
    settle(client)  # the matching the new instance triggered
    data: dict[str, Any] = r.json()
    return data


def test_instance_needs_no_code_and_hides_the_key(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, _agent, admin = env
    body = {"name": "portainer-example", "url": URL, "api_key": sx.PORTAINER_KEY}
    # A wrong key is refused before anything is saved.
    r = client.post("/api/v1/portainer-instances", json={**body, "api_key": "ptr_wrong"})
    assert r.status_code == 502 and r.json()["code"] == "key_refused"
    r = client.post("/api/v1/portainer-instances", json=body)
    assert r.status_code == 201, r.text
    inst = r.json()
    assert inst["version"] == "2.45.5" and inst["version_supported"] is True
    assert inst["tls_mode"] == "system"
    assert sx.PORTAINER_KEY not in r.text
    listed = client.get("/api/v1/portainer-instances")
    assert sx.PORTAINER_KEY not in listed.text and listed.json()[0]["id"] == inst["id"]
    stored = rows(client, select(PortainerInstance))[0]
    assert sx.PORTAINER_KEY.encode() not in stored.api_key
    # http:// needs the explicit opt-in.
    r = client.patch(
        f"/api/v1/portainer-instances/{inst['id']}",
        json={"url": "http://192.0.2.5:9000"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "url_invalid"
    r = client.patch(f"/api/v1/portainer-instances/{inst['id']}", json={"name": "renamed"})
    assert r.status_code == 200 and r.json()["name"] == "renamed"
    # A new address (or HTTP, or another trust) needs the key again: the stored key is sent
    # only to the server it was confirmed for.
    other = "https://portainer-new.example.test:9443"
    settle(client)  # the matching the rename triggered
    sent_before = len(fake.requests)
    r = client.patch(
        f"/api/v1/portainer-instances/{inst['id']}",
        json={"name": "renamed", "url": other},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "api_key_required"
    settle(client)
    assert len(fake.requests) == sent_before  # nothing was sent anywhere
    r = client.patch(
        f"/api/v1/portainer-instances/{inst['id']}",
        json={"name": "renamed", "url": URL + "/"},  # the same address: no key needed
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200, r.text
    r = client.patch(
        f"/api/v1/portainer-instances/{inst['id']}",
        json={"url": other, "api_key": sx.PORTAINER_KEY},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200 and r.json()["url"] == other
    r = client.post(f"/api/v1/portainer-instances/{inst['id']}/test")
    assert r.json() == {"version": "2.45.5", "supported": True, "environment_count": 4}
    audit = rows(client, select(AuditEntry).where(AuditEntry.action.like("portainer.%")))
    assert [a.action for a in audit if a.outcome == "success"] == [
        "portainer.create",
        "portainer.update",
        "portainer.update",
        "portainer.update",
        "portainer.test",
    ]
    assert all(sx.PORTAINER_KEY not in str(a.detail) for a in audit)


def test_environments_and_engine_id_matching(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, agent, admin = env
    inst = add_instance(client, c, admin)
    with connected_node(client, agent, c, admin) as (node, _ws):
        sync(client)
        body = client.get(f"/api/v1/nodes/{node.node_id}").json()
        assert body["portainer_match"] == "matched"
        assert body["portainer_endpoint_id"] == 2
        envs = {
            e["id"]: e
            for e in client.get(f"/api/v1/portainer-instances/{inst['id']}/environments").json()
        }
        assert envs[2]["engine_id"] == fx.ENGINE_ID and envs[2]["node_name"] == "node-example"
        assert envs[2]["match"] == "matched"
        assert envs[3]["supported"] is True and envs[3]["engine_id"] is None  # an Edge Agent, down
        assert envs[4]["supported"] is False and envs[4]["type_name"] == "edge_kubernetes"
        assert ("GET", "/api/endpoints/4/docker/info") not in fake.requests
        # A second environment on the same engine (K9): no link, duplicate flag.
        fake.endpoints.append(fake.endpoints[1] | {"Id": 5, "Name": "same-agent"})
        fake.engine_ids[5] = fx.ENGINE_ID
        sync(client)
        body = client.get(f"/api/v1/nodes/{node.node_id}").json()
        assert body["portainer_match"] == "duplicate_engine_id"
        assert body["portainer_instance_id"] is None
        # Unreachable instance: the earlier state is kept, the error recorded.
        fake.endpoints.pop()
        sync(client)
        assert client.get(f"/api/v1/nodes/{node.node_id}").json()["portainer_match"] == "matched"
        fake.down = True
        sync(client)
        assert client.get(f"/api/v1/nodes/{node.node_id}").json()["portainer_match"] == "matched"
        assert client.get("/api/v1/portainer-instances").json()[0]["last_error"]
        fake.down = False
        # The environment is listed but down, or its docker/info fails: the engine ID is
        # unknown, not different, and the link is kept.
        fake.endpoints[1]["Status"] = 2
        sync(client)
        assert client.get(f"/api/v1/nodes/{node.node_id}").json()["portainer_endpoint_id"] == 2
        fake.endpoints[1]["Status"] = 1
        del fake.engine_ids[2]
        sync(client)
        assert client.get(f"/api/v1/nodes/{node.node_id}").json()["portainer_endpoint_id"] == 2
        # Gone from the list: unlinked.
        removed = fake.endpoints.pop(1)
        sync(client)
        body = client.get(f"/api/v1/nodes/{node.node_id}").json()
        assert body["portainer_endpoint_id"] is None and body["portainer_match"] == "none"
        fake.endpoints.insert(1, removed)


def test_same_engine_in_two_instances_is_a_duplicate_in_both_lists(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    first = add_instance(client, c, admin)
    # The fake answers every instance alike: the node's engine is in both.
    second = add_instance(
        client, c, admin, name="portainer-example-2", url="https://portainer2.example.test"
    )
    with connected_node(client, agent, c, admin) as (node, _ws):
        sync(client)
        body = client.get(f"/api/v1/nodes/{node.node_id}").json()
        assert body["portainer_match"] == "duplicate_engine_id"
        for inst in (first, second):
            envs = {
                e["id"]: e
                for e in client.get(f"/api/v1/portainer-instances/{inst['id']}/environments").json()
            }
            assert envs[2]["match"] == "duplicate_engine_id", envs[2]


def test_portainer_stack_definition(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, agent, admin = env
    add_instance(client, c, admin)
    # Stack 7 is "example" on environment 2 with ProjectPath = the working_dir label.
    fake.stacks = [stack_record(7, "example", 2), stack_record(8, "tool-example", 2)]
    fake.files = {7: sx.COMPOSE}
    with connected_node(client, agent, c, admin) as (_node, ws):
        sync(client)
        inv = fx.default_inventory()
        for cont in inv.stacks[0].containers:
            cont.compose.working_dir = "/data/compose/7"
        send(ws, pb.Frame(inventory=inv))
        seen = answer_reads(
            ws,
            {
                "compose:example": compose_result(files=False),
                "container:tool-example": container_result(),
            },
        )
        assert seen["compose:example"].read_definition.read_compose_files is False
        assert seen["container:tool-example"].read_definition.read_compose_files is False
        stacks: dict[str, Any] = {}

        def read() -> bool:
            nonlocal stacks
            stacks = {s["key"]: s for s in client.get("/api/v1/stacks").json()}
            return all(s["definition_read_at"] for s in stacks.values())

        wait_until(read)
        compose = stacks["compose:example"]
        assert compose["kind"] == "portainer" and compose["portainer_stack_id"] == 7
        assert compose["definition_source"] == "portainer"
        assert stacks["container:tool-example"]["kind"] == "container"  # names alone never match
        view = client.get(f"/api/v1/stacks/{compose['id']}/definitions/1").json()
        names = [p["name"] for p in view["parts"]]
        assert names == [
            "portainer/docker-compose.yml",
            "portainer/stack.env",
            "portainer/stack.json",
            "docker",
        ]
        assert sx.PORTAINER_ENV_SECRET not in str(view) and sx.INLINE_SECRET not in str(view)
        # Portainer unreachable: Portainer part kept, flag set, source falls back.
        fake.down = True
        op_id = client.post(f"/api/v1/stacks/{compose['id']}/definition/read").json()[
            "operation_id"
        ]
        op = expect_operation(ws)
        assert op.read_definition.read_compose_files is False  # the earlier match stands
        answer = compose_result(files=False)
        send(ws, pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op_id)))
        answer.operation_id = op_id
        send(ws, pb.Frame(operation_result=answer))
        wait_operation(client, op_id)
        stack = client.get(f"/api/v1/stacks/{compose['id']}").json()
        assert stack["definition_flags"]["portainer_unreachable"] is True
        assert stack["definition_source"] == "docker"
        assert len(client.get(f"/api/v1/stacks/{compose['id']}/definitions").json()) == 1
        # The stack's containers are gone (missing): the periodic sync keeps its match.
        fake.down = False
        inv = fx.default_inventory()
        del inv.stacks[0]
        send(ws, pb.Frame(inventory=inv))
        wait_until(
            lambda: client.get(f"/api/v1/stacks/{compose['id']}").json()["status"] == "missing"
        )
        sync(client)
        stack = client.get(f"/api/v1/stacks/{compose['id']}").json()
        assert stack["kind"] == "portainer" and stack["portainer_stack_id"] == 7


def test_same_name_project_started_by_hand_is_not_matched(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, agent, admin = env
    add_instance(client, c, admin)
    fake.stacks = [stack_record(7, "example", 2)]
    with connected_node(client, agent, c, admin) as (_node, ws):
        sync(client)
        send(ws, pb.Frame(inventory=fx.default_inventory()))  # working_dir /srv/example/app
        seen = answer_reads(
            ws, {"compose:example": compose_result(), "container:tool-example": container_result()}
        )
        assert seen["compose:example"].read_definition.read_compose_files is True
        wait_until(
            lambda: all(s["definition_read_at"] for s in client.get("/api/v1/stacks").json())
        )
        stacks = {s["key"]: s for s in client.get("/api/v1/stacks").json()}
        assert stacks["compose:example"]["kind"] == "compose"
        assert stacks["compose:example"]["definition_source"] == "compose_files"


def test_install_agent_through_portainer(
    env: tuple[TestClient, TestClient, Admin],
    c: Clock,
    fake: FakePortainer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, agent, admin = env
    inst = add_instance(client, c, admin)
    alone: list[bool] = []
    installed = install.install_agent

    async def install_agent(*args: Any) -> str:
        sync = client.app.state.runtime.portainer  # type: ignore[attr-defined]
        alone.append(sync.write_lock(UUID(inst["id"])).locked())
        return await installed(*args)

    monkeypatch.setattr(install, "install_agent", install_agent)
    fake.engine_ids[2] = "NEW:ENGINE:ID"
    body = {"name": "node-portainer", "instance_id": inst["id"], "endpoint_id": 2}
    r = client.post(
        "/api/v1/nodes/enrollment/portainer",
        json={**body, "endpoint_id": 4},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "environment_unsupported"
    r = client.post("/api/v1/nodes/enrollment/portainer", json=body)  # no code needed
    assert r.status_code == 201, r.text
    assert "token" not in r.text.lower()
    assert alone == [True]  # never during a backup of the instance
    created = fake.bodies["create"]
    env_vars = dict(item.split("=", 1) for item in created["Env"])
    token = env_vars["FERRYWAY_ENROLL_TOKEN"]
    assert token not in r.text
    assert created["Labels"] == {"io.ferryway.component": "agent"}
    assert created["HostConfig"]["CapDrop"] == ["ALL"]
    assert env_vars["FERRYWAY_CENTRAL_URL"] == "https://central.example.test:8443"
    # The agent starts and enrols with that token. The token alone links nothing (it can be
    # read in the container's environment): the node is linked by its engine ID.
    _key, csr = new_csr()
    r = enroll(agent, token, csr)
    assert r.status_code == 200, r.text
    node = rows(client, select(Node).where(Node.name == "node-portainer"))[0]
    assert node.portainer_endpoint_id is None and node.portainer_match is None
    client.portal.call(client.app.state.runtime.portainer.sync_all)  # type: ignore[attr-defined]
    node = rows(client, select(Node).where(Node.name == "node-portainer"))[0]
    assert node.portainer_endpoint_id is None  # environment 2 reports another engine
    fake.engine_ids[2] = "ABCD:EFGH:IJKL"  # the engine ID the agent reported
    client.portal.call(client.app.state.runtime.portainer.sync_all)  # type: ignore[attr-defined]
    node = rows(client, select(Node).where(Node.name == "node-portainer"))[0]
    assert node.portainer_endpoint_id == 2 and str(node.portainer_instance_id) == inst["id"]
    # The engine is now a node: a second installation is refused.
    r = client.post(
        "/api/v1/nodes/enrollment/portainer",
        json={**body, "name": "node-again"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 409 and r.json()["code"] == "engine_in_use"
    # Revoke and delete with removal through Portainer.
    r = client.post(
        f"/api/v1/nodes/{node.id}/revoke",
        json={"name": "node-portainer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200
    r = client.request(
        "DELETE",
        f"/api/v1/nodes/{node.id}",
        json={"name": "node-portainer", "remove_through_portainer": True},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200, r.text
    assert r.json()["portainer_removed"] is True
    deleted = [p for p, _ in fake.bodies["deleted"]]
    assert "/containers/ferryway-agent" in deleted and "/volumes/ferryway-agent-state" in deleted
    actions = [a.action for a in rows(client, select(AuditEntry))]
    assert "node.enroll_portainer" in actions and "node.agent_remove_portainer" in actions
    audit_text = str([a.detail for a in rows(client, select(AuditEntry))])
    assert token not in audit_text


def test_failed_install_ends_the_token(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, _agent, admin = env
    inst = add_instance(client, c, admin)
    fake.engine_ids[2] = "NEW:ENGINE:ID"
    fake.containers["ferryway-agent"] = {"state": "running"}
    body = {"name": "node-portainer", "instance_id": inst["id"], "endpoint_id": 2}
    r = client.post(
        "/api/v1/nodes/enrollment/portainer", json=body, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 409 and r.json()["code"] == "agent_container_exists"
    # The token of the failed attempt no longer works (it never left the central).
    failures = [
        a
        for a in rows(client, select(AuditEntry))
        if a.action == "node.enroll_portainer" and a.outcome == "failure"
    ]
    assert failures and failures[-1].detail["reason"] == "agent_container_exists"


def test_delete_instance_unlinks(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, agent, admin = env
    inst = add_instance(client, c, admin)
    with connected_node(client, agent, c, admin) as (node, _ws):
        sync(client)
        assert client.get(f"/api/v1/nodes/{node.node_id}").json()["portainer_match"] == "matched"
        r = client.request(
            "DELETE",
            f"/api/v1/portainer-instances/{inst['id']}",
            json={"name": "wrong"},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 422
        r = client.request(
            "DELETE",
            f"/api/v1/portainer-instances/{inst['id']}",
            json={"name": "portainer-example"},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 200
        settle(client)  # the definition reads the removal requested
        body = client.get(f"/api/v1/nodes/{node.node_id}").json()
        assert body["portainer_instance_id"] is None and body["portainer_match"] is None
        # Matching again (no instance left) gives the same state as the removal.
        sync(client)
        body = client.get(f"/api/v1/nodes/{node.node_id}").json()
        assert body["portainer_instance_id"] is None and body["portainer_match"] is None


def test_registering_the_instance_later_rereads_the_definition(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    client, agent, admin = env
    fake.stacks = [stack_record(7, "example", 2)]
    fake.files = {7: sx.COMPOSE}
    with connected_node(client, agent, c, admin) as (_node, ws):
        inv = fx.default_inventory()
        for cont in inv.stacks[0].containers:
            cont.compose.working_dir = "/data/compose/7"
        send(ws, pb.Frame(inventory=inv))
        moved = compose_result(files=False, missing=True, drift=pb.DEFINITION_DRIFT_MOVED)
        moved.definition.working_dir = "/data/compose/7"
        answer_reads(ws, {"compose:example": moved, "container:tool-example": container_result()})
        wait_until(
            lambda: all(s["definition_read_at"] for s in client.get("/api/v1/stacks").json())
        )
        stack = {s["key"]: s for s in client.get("/api/v1/stacks").json()}["compose:example"]
        assert stack["definition_flags"]["portainer_hint"] is True
        assert stack["definition_source"] == "docker"
        # The administrator registers the instance, as the hint says: the match changes and
        # the definition is read again, now from Portainer.
        add_instance(client, c, admin)
        sync(client)
        seen = answer_reads(ws, {"compose:example": compose_result(files=False)})
        assert seen["compose:example"].read_definition.read_compose_files is False

        def from_portainer() -> bool:
            s = client.get(f"/api/v1/stacks/{stack['id']}").json()
            return bool(s["definition_source"] == "portainer")

        wait_until(from_portainer)
        stack = client.get(f"/api/v1/stacks/{stack['id']}").json()
        assert stack["kind"] == "portainer" and "portainer_hint" not in stack["definition_flags"]


def test_definition_of_an_edge_stack_comes_from_portainer(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    """Its files are in the Edge Agent's container: the node has none to read."""
    client, agent, admin = env
    fake.endpoints[1] = endpoint(2, "node-env", 4)
    fake.edge_stacks = {5: ("Example", sx.COMPOSE)}
    add_instance(client, c, admin)
    folder = "/tmp/edge_stacks/5"  # noqa: S108
    with connected_node(client, agent, c, admin) as (_node, ws):
        sync(client)
        inv = fx.default_inventory()
        inv.stacks[0].key = "compose:edge_example"
        inv.stacks[0].name = "edge_example"
        for cont in inv.stacks[0].containers:
            cont.compose.project = "edge_example"
            cont.compose.working_dir = folder
        send(ws, pb.Frame(inventory=inv))
        missing = compose_result(files=False, missing=True, drift=pb.DEFINITION_DRIFT_MOVED)
        missing.definition.stack_key = "compose:edge_example"
        missing.definition.working_dir = folder
        del missing.definition.config_files[:], missing.definition.missing_files[:]
        missing.definition.config_files.append(f"{folder}/docker-compose.yml")
        missing.definition.missing_files.append(f"{folder}/docker-compose.yml")
        answer_reads(
            ws, {"compose:edge_example": missing, "container:tool-example": container_result()}
        )
        wait_until(
            lambda: all(s["definition_read_at"] for s in client.get("/api/v1/stacks").json())
        )
        stack = {s["key"]: s for s in client.get("/api/v1/stacks").json()}["compose:edge_example"]
        assert stack["definition_source"] == "portainer"
        assert stack["definition_drift"] == "not_applicable"
        assert stack["portainer_stack_id"] is None  # not one of Portainer's own stacks
    assert ("GET", "/api/edge_stacks/5/file") in fake.requests


def _portainer_inventory() -> pb.Inventory:
    inv = fx.default_inventory()
    for cont in inv.stacks[0].containers:
        cont.compose.working_dir = "/data/compose/7"
    return inv


def _moved() -> pb.OperationResult:
    answer = compose_result(files=False, missing=True, drift=pb.DEFINITION_DRIFT_MOVED)
    answer.definition.working_dir = "/data/compose/7"
    return answer


def test_stack_matched_while_its_first_read_is_open(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    """The node's first read may start before its stacks are matched, so the agent looks for the
    Compose files on the node. Portainer keeps them: they were not moved."""
    client, agent, admin = env
    add_instance(client, c, admin)
    fake.files = {7: sx.COMPOSE}
    with connected_node(client, agent, c, admin) as (_node, ws):
        sync(client)
        send(ws, pb.Frame(inventory=_portainer_inventory()))
        ops = [expect_operation(ws) for _ in range(2)]
        reads = {op.read_definition.stack_key: op for op in ops}
        assert reads["compose:example"].read_definition.read_compose_files is True
        fake.stacks = [stack_record(7, "example", 2)]
        sync(client)
        accept(ws, reads["compose:example"])
        finish(ws, reads["compose:example"], _moved())
        wait_operation(client, reads["compose:example"].operation_id)
        stacks = {s["key"]: s for s in client.get("/api/v1/stacks").json()}
        stack = client.get(f"/api/v1/stacks/{stacks['compose:example']['id']}").json()
        assert stack["definition_source"] == "portainer"
        assert stack["definition_drift"] == "not_applicable"
        view = client.get(f"/api/v1/stacks/{stack['id']}/definitions/1").json()
        assert not [p for p in view["parts"] if p["name"].startswith("compose")]


def test_stack_matched_while_its_read_is_being_saved_is_read_again(
    env: tuple[TestClient, TestClient, Admin],
    c: Clock,
    fake: FakePortainer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, agent, admin = env
    add_instance(client, c, admin)
    fake.files = {7: sx.COMPOSE}
    save = store.save_definition

    async def matched_first(runtime: Any, **kw: Any) -> str:
        if not fake.stacks:
            fake.stacks = [stack_record(7, "example", 2)]
            await runtime.portainer.sync_all()
        return await save(runtime, **kw)

    monkeypatch.setattr(store, "save_definition", matched_first)
    with connected_node(client, agent, c, admin) as (_node, ws):
        sync(client)
        send(ws, pb.Frame(inventory=_portainer_inventory()))
        ops = [expect_operation(ws) for _ in range(2)]
        read = next(o for o in ops if o.read_definition.stack_key == "compose:example")
        accept(ws, read)
        finish(ws, read, _moved())
        again = expect_operation(ws)
        assert again.read_definition.stack_key == "compose:example"
        assert again.read_definition.read_compose_files is False


def test_deleting_an_old_node_never_removes_the_agent_of_a_new_one(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer
) -> None:
    """Revoke node A, enrol the same host again as node B, then delete A with "remove through
    Portainer": B's agent container and state volume have the same names and must stay."""
    client, agent, admin = env
    add_instance(client, c, admin)
    with connected_node(client, agent, c, admin, name="node-old") as (old, _ws):
        sync(client)
        assert client.get(f"/api/v1/nodes/{old.node_id}").json()["portainer_endpoint_id"] == 2
    r = client.post(
        f"/api/v1/nodes/{old.node_id}/revoke",
        json={"name": "node-old"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200
    with connected_node(client, agent, c, admin, name="node-new") as (new, _ws):
        sync(client)
        assert client.get(f"/api/v1/nodes/{new.node_id}").json()["portainer_endpoint_id"] == 2
        r = client.request(
            "DELETE",
            f"/api/v1/nodes/{old.node_id}",
            json={"name": "node-old", "remove_through_portainer": True},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["portainer_removed"] is False and body["portainer_error"] == "agent_in_use"
        assert body["agent_in_use"] is True
        assert "deleted" not in fake.bodies


@pytest.mark.parametrize("linked", [False, True])
def test_reads_after_an_inventory_during_a_pending_matching_round(
    env: tuple[TestClient, TestClient, Admin], c: Clock, fake: FakePortainer, linked: bool
) -> None:
    """The inventory is stored while the matching round its node's connection triggered still
    waits for Portainer: the definition reads it asks for are sent all the same (unlinked
    node: nothing to match; linked node: the read matches its stack itself)."""
    import asyncio

    from tests.agents import add_node, channel, connect

    client, agent, admin = env
    add_instance(client, c, admin)
    fake.stacks = [stack_record(7, "example", 2)]
    fake.files = {7: sx.COMPOSE}
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    portainer = runtime.portainer
    gate = asyncio.Event()
    views = portainer.environment_views

    async def held(access: Any) -> Any:
        await gate.wait()
        return await views(access)

    node = add_node(client, agent, c, admin)
    engine = fx.ENGINE_ID if linked else "OTHER:ENGINE:ID"
    try:
        if linked:
            with channel(agent, node.fingerprint) as ws:
                connect(ws, docker_engine_id=engine)
            sync(client)
        portainer.environment_views = held
        with channel(agent, node.fingerprint) as ws:
            connect(ws, docker_engine_id=engine)  # triggers a round, held before Portainer
            assert portainer._lock.locked() or portainer._tasks
            inv = fx.default_inventory()
            for cont in inv.stacks[0].containers:
                cont.compose.working_dir = "/data/compose/7"
            send(ws, pb.Frame(inventory=inv))
            seen = answer_reads(
                ws,
                {
                    "compose:example": compose_result(files=False),
                    "container:tool-example": container_result(),
                },
            )
            assert seen["compose:example"].read_definition.read_compose_files is not linked
            assert portainer._tasks, "the round is still pending"
            client.portal.call(gate.set)
            settle(client)
    finally:
        portainer.environment_views = views
        client.portal.call(gate.set)
