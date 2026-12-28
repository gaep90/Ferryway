# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""Between which nodes a stack can migrate and how it is created there (design of the phase 2
routes, 1.4): Docker and Portainer nodes in every combination, one or two Portainer instances, a
Portainer that does not answer. Every value is invented."""

from contextlib import ExitStack
from typing import Any
from uuid import UUID

import httpx2 as httpx
import pytest
from sqlalchemy import select, update

from ferryway_central.db.models import Node, PortainerInstance, Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.ids import uuid7
from ferryway_central.migration import model as mm
from ferryway_central.migration import routes
from ferryway_central.portainer.client import parse_stack
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.fake_portainer import CreatingPortainer, stack_record
from tests.migration_fixtures import arrival_check, source_check
from tests.migration_seed import seed
from tests.restore_fixtures import default_answer
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    accept_all,
    c,
    env,
    plan,
    post_pumping,
    precopied,
    pump,
    switched,
)
from tests.test_migration_safety import portainer  # noqa: F401  (fixture)

A, B = uuid7(), uuid7()
GIT = {
    "URL": "https://git.example.test/team/app.git",
    "ReferenceName": "refs/heads/main",
    "ConfigFilePath": "docker-compose.yml",
    "Authentication": None,
    "ConfigHash": "abc123",
    "TLSSkipVerify": False,
}
FILE = {
    "docker": {"containers": [{"labels": {"com.docker.compose.project": "example"}}]},
    "portainer": {"file": "services: {}\n", "env": []},
}
COMPOSE = {
    "compose": {"config_files": ["/srv/example/compose.yml"], "files": [], "missing_files": []}
}


# --- the choice ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bundle", "possible", "old", "arrival", "route", "reason"),
    [
        (COMPOSE, False, False, None, "agent_compose", None),
        ({}, False, False, None, "agent_description", None),
        # Answer c: from Portainer to a Docker node never from Compose files.
        (COMPOSE, True, True, None, "agent_description", "leaves_portainer"),
        (COMPOSE, True, False, A, "portainer", None),
        (COMPOSE, False, False, A, "agent_compose", "portainer_not_expressible"),
        ({}, False, True, A, "agent_description", "portainer_not_expressible"),
        ({}, True, True, B, "portainer", None),
    ],
)
def test_the_route(
    monkeypatch: pytest.MonkeyPatch,
    bundle: dict[str, Any],
    possible: bool,
    old: bool,
    arrival: UUID | None,
    route: str,
    reason: str | None,
) -> None:
    answer = (
        (True, None, {"name": "example", "file": "", "env": []})
        if possible
        else (False, "portainer_not_expressible", None)
    )
    monkeypatch.setattr(routes.rplan, "portainer_route", lambda _b, _k: answer)
    found = routes.choose(bundle, "compose", old_in_portainer=old, arrival=arrival)
    assert (found.route, found.reason) == (route, reason)
    assert found.name == ("example" if route == "portainer" else None)


def test_what_a_new_portainer_stack_loses() -> None:
    raw = stack_record(5, "example", 1, git=GIT)
    assert routes.lost(parse_stack(raw)) == ["git"]
    raw["AutoUpdate"] = {"Webhook": "test-only-webhook-id", "Interval": "5m"}
    raw["ResourceControl"] = {"UserAccesses": [{"UserId": 2}], "AdministratorsOnly": False}
    record = parse_stack(raw)
    assert routes.lost(record) == ["git", "webhook", "updates", "access"]
    assert "test-only-webhook-id" not in repr(record)


# --- between real nodes --------------------------------------------------------------------------


def change(env: Env, statement: Any) -> None:
    async def go() -> None:
        async with runtime_of(env.client).session_factory() as db:
            await db.execute(statement)
            await db.commit()

    call(env.client, go)


def leave_portainer(env: Env, *nodes: Any) -> None:
    """These nodes are plain Docker nodes."""
    change(
        env,
        update(Node)
        .where(Node.id.in_([UUID(n.node_id) for n in nodes]))
        .values(portainer_instance_id=None, portainer_endpoint_id=None, portainer_match="none"),
    )


def in_portainer(env: Env, stack_id: int = 5) -> UUID:
    """The stack ``example`` is a stack of the registered Portainer."""
    inst: UUID = env.rows(select(PortainerInstance.id))[0]
    change(
        env,
        update(Stack)
        .where(Stack.key == "compose:example")
        .values(kind="portainer", portainer_instance_id=inst, portainer_stack_id=stack_id),
    )
    return inst


def second_instance(env: Env, first: CreatingPortainer, node: Any) -> CreatingPortainer:
    """``node`` belongs to another Portainer, as its environment 2."""
    from ferryway_central.security import crypto

    runtime = runtime_of(env.client)
    other = CreatingPortainer()
    other.fake.key = "test-only-second-key"
    fakes = {"portainer-example": first, "portainer-example-b": other}

    async def go() -> None:
        assert runtime.keys is not None
        async with runtime.session_factory() as db:
            inst = PortainerInstance(
                name="portainer-example-b", url="https://portainer-b.example.test"
            )
            crypto.seal(runtime.keys.db_secrets, inst, "api_key", other.fake.key.encode())
            db.add(inst)
            await db.flush()
            await db.execute(
                update(Node)
                .where(Node.id == UUID(node.node_id))
                .values(portainer_instance_id=inst.id)
            )
            await db.commit()

    call(env.client, go)
    assert runtime.portainer is not None
    runtime.portainer.transport = lambda access: httpx.MockTransport(fakes[access.name].handle)
    return other


def rows(env: Env, mid: str) -> dict[str, dict[str, Any]]:
    return {f"{r['check']}.{r['outcome']}": r for r in env.get(mid)["checks"]}


def target(env: Env, n: Nodes) -> dict[str, Any]:
    r = env.client.get("/api/v1/migrations/targets", params={"stack_id": env.stack_id()})
    assert r.status_code == 200, r.text
    assert r.json()["migratable"] == {"ok": True, "reason": None}
    return next(t for t in r.json()["targets"] if t["node_id"] == n.nb.node_id)


def confirmed(env: Env, n: Nodes, mid: str) -> None:
    # The containers Portainer started (the agent's own are there already).
    n.b.inventory = fx.default_inventory(inventory_id="inv-b-running")
    r = post_pumping(env, n.agents, f"/api/v1/migrations/{mid}/confirm", {"name": "example"})
    assert r.status_code == 202, r.text
    pump(n.agents, lambda: env.state(mid) == "closed", 40)


def test_docker_to_docker(env: Env, portainer: CreatingPortainer) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        leave_portainer(env, n.na, n.nb)
        found = target(env, n)
        assert found["eligible"] and found["portainer"] is None and found["route"] == "agent"
        mid = switched(env, n)
        assert rows(env, mid)["recreate.agent"]["level"] == "green"
        assert "recreate.agent_route" not in rows(env, mid)
        assert env.state(mid) == "pending_confirmation"
        confirmed(env, n, mid)
        assert portainer.fake.requests == []


@pytest.mark.parametrize("managed", [False, True])
def test_the_new_node_is_asked_about_the_recreate_the_agent_will_do(
    env: Env, portainer: CreatingPortainer, managed: bool
) -> None:
    """Also when Portainer could take the definition but does not create the stack: a refusal is
    a red row while the stack still runs."""
    portainer.fake.stacks = [stack_record(5, "example", 1)]

    def refused(_op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_stack_check=pb.RestoreStackRecreateResult(
                failure=pb.RESTORE_FAILURE_UNSAFE_SETTING
            ),
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.check": refused})
        if managed:
            in_portainer(env)
            leave_portainer(env, n.nb)
        else:
            leave_portainer(env, n.na, n.nb)
        mid = plan(env, n)
        [asked] = n.b.of_type("restore.stack.check")
        source = pb.RestoreDefinitionSource.Name(asked.restore_stack_check.source)
        assert source.endswith("DESCRIPTION" if managed else "COMPOSE_FILES"), source
        assert rows(env, mid)["recreate.unsafe_setting"]["level"] == "red"


def test_docker_to_portainer(env: Env, portainer: CreatingPortainer) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        leave_portainer(env, n.na)
        found = target(env, n)
        assert found["eligible"] and found["route"] == "portainer"
        mid = switched(env, n)
        assert env.state(mid) == "pending_confirmation", env.get(mid)
        assert [c["endpoint"] for c in portainer.created] == [2]
        row = env.rows(select(Stack).where(Stack.key == "compose:example"))[0]
        assert row.portainer_stack_id == 77 and row.kind == "portainer"
        confirmed(env, n, mid)
        assert portainer.deleted == []


def test_portainer_to_docker(env: Env, portainer: CreatingPortainer) -> None:
    portainer.fake.stacks = [stack_record(5, "example", 1)]
    with ExitStack() as stack:
        n = Nodes(env, stack)
        in_portainer(env)
        leave_portainer(env, n.nb)
        mid = plan(env, n)
        found = rows(env, mid)
        assert found["recreate.leaves_portainer"]["level"] == "yellow"
        assert found["recreate.definition_docker"]["level"] == "yellow"
        r = env.client.post(f"/api/v1/migrations/{mid}/cancel", json={})
        assert r.status_code in (200, 202, 204), r.text
        mid = switched(env, n)
        body = env.get(mid)
        assert body["state"] == "pending_confirmation" and body["route"] == "agent_description"
        assert portainer.created == [] and portainer.deleted == []
        row = env.rows(select(Stack).where(Stack.key == "compose:example"))[0]
        assert row.portainer_stack_id is None and row.kind == "compose"
        confirmed(env, n, mid)
        assert portainer.deleted == [5]


@pytest.mark.parametrize(
    ("subnet", "fixed", "sent"),
    [
        ("172.23.0.0/16", "", []),
        ("192.168.48.0/20", "", []),
        ("172.23.0.0/16", "172.23.0.10", ["172.23.0.0/16"]),
        ("10.20.30.0/24", "", ["10.20.30.0/24"]),
    ],
)
def test_the_projects_own_network_is_made_for_the_description_route(
    env: Env, portainer: CreatingPortainer, subnet: str, fixed: str, sent: list[str]
) -> None:
    """No Compose makes it there (e2e of 23 Dec: ``network_missing: ..._default``). A subnet that
    Docker chose is not asked for again: on another node it is often taken."""
    portainer.fake.stacks = [stack_record(5, "example", 1)]
    own = {"com.docker.compose.project": "example"}

    def source(op: pb.Operation) -> pb.OperationResult:
        answer = source_check(op)
        found = answer.migration_source_check
        spec = pb.RestoreNetworkCreateParams(name="example_default", driver="bridge", labels=own)
        spec.ipam.add(subnet=subnet)
        found.networks.add(spec=spec, external=False, containers=["example-app-1"])
        if fixed:
            found.fixed_addresses.add(
                container="example-app-1", network="example_default", ipv4=fixed
            )
        return answer

    def check(op: pb.Operation) -> pb.OperationResult:
        answer = arrival_check(op)
        for net in op.migration_check.networks:
            answer.migration_check.networks.add(
                name=net.spec.name, status=pb.MIGRATION_NETWORK_STATUS_ABSENT
            )
        return answer

    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_SOURCE_CHECK: source}, b={mm.TYPE_CHECK: check})
        in_portainer(env)
        leave_portainer(env, n.nb)
        mid = precopied(env, n)
        assert rows(env, mid)["networks.create"]["params"]["items"] == ["example_default"]
        [create] = n.b.of_type("restore.network.create")
        made = create.restore_network_create
        assert made.name == "example_default" and dict(made.labels) == own
        assert [p.subnet for p in made.ipam] == sent
        checked = n.b.of_type(mm.TYPE_CHECK)[-1].migration_check.networks[0].spec
        assert [p.subnet for p in checked.ipam] == sent


@pytest.mark.parametrize(
    ("subnet", "fixed", "row"),
    [
        ("172.18.0.0/16", "", "new_subnet"),
        ("172.18.0.0/16", "172.18.0.10", "subnet_overlap"),
        ("10.20.30.0/24", "", "subnet_overlap"),
    ],
)
def test_an_external_network_whose_subnet_docker_chose(
    env: Env, subnet: str, fixed: str, row: str
) -> None:
    """``docker network create proxy-example`` takes the first free subnet of the node, and on the
    other node another network has it already (e2e of 23 Dec, Portainer 2.45: ``subnet_overlap``
    with nothing the user could do). It gets a free one there, once the user has accepted it. A
    subnet somebody wrote, or with a fixed address on it, stays refused."""
    name = "proxy-example"
    there = False

    def source(op: pb.Operation) -> pb.OperationResult:
        answer = source_check(op)
        found = answer.migration_source_check
        spec = pb.RestoreNetworkCreateParams(name=name, driver="bridge")
        spec.ipam.add(subnet=subnet)
        found.networks.add(spec=spec, external=True, containers=["example-app-1"])
        if fixed:
            found.fixed_addresses.add(container="example-app-1", network=name, ipv4=fixed)
        return answer

    def check(op: pb.Operation) -> pb.OperationResult:
        answer = arrival_check(op)
        [net] = op.migration_check.networks
        assert [p.subnet for p in net.spec.ipam] == [subnet], "the node is asked about the real one"
        state = answer.migration_check.networks.add(name=name)
        if there:
            state.status = pb.MIGRATION_NETWORK_STATUS_CONFLICT
            state.differences.append("ipam")
        else:
            state.status = pb.MIGRATION_NETWORK_STATUS_SUBNET_OVERLAP
            state.overlaps_with = "other_default"
        return answer

    def create(op: pb.Operation) -> pb.OperationResult | None:
        nonlocal there
        there = True
        return default_answer(op)

    with ExitStack() as stack:
        n = Nodes(
            env,
            stack,
            a={mm.TYPE_SOURCE_CHECK: source},
            b={mm.TYPE_CHECK: check, "restore.network.create": create},
        )
        mid = plan(env, n)
        found = rows(env, mid)[f"networks.{row}"]
        assert found["params"]["items"] == [{"network": name, "with": "other_default"}]
        assert found["level"] == ("yellow" if row == "new_subnet" else "red")
        if row != "new_subnet":
            return
        accept_all(env, mid)
        assert env.client.post(f"/api/v1/migrations/{mid}/precopy").status_code == 202
        pump(n.agents, lambda: env.state(mid) in ("precopied", "failed"), 40)
        assert env.state(mid) == "precopied", env.get(mid)["failure_reason"]
        [made] = n.b.of_type("restore.network.create")
        assert made.restore_network_create.name == name
        assert not made.restore_network_create.ipam, "Docker chooses there too"
        # Made by this migration: the difference is the one already accepted.
        assert rows(env, mid)["networks.same"]["params"]["items"] == [name]


def test_two_portainer_instances(env: Env, portainer: CreatingPortainer) -> None:
    raw = stack_record(5, "example", 1, git=GIT)
    portainer.fake.stacks = [raw]
    with ExitStack() as stack:
        n = Nodes(env, stack)
        in_portainer(env)
        other = second_instance(env, portainer, n.nb)
        # The same number on the other instance is somebody else's stack.
        other.fake.stacks = [stack_record(5, "unrelated", 1)]
        mid = switched(env, n)
        row = rows(env, mid)["recreate.portainer_new_stack"]
        assert row["level"] == "yellow" and row["params"]["items"] == ["git"]
        assert env.state(mid) == "pending_confirmation", env.get(mid)
        assert portainer.created == [] and portainer.deleted == []
        assert [c["endpoint"] for c in other.created] == [2]
        confirmed(env, n, mid)
        assert portainer.deleted == [5] and other.deleted == []


def test_a_portainer_that_does_not_answer_is_red_only_when_needed(
    env: Env, portainer: CreatingPortainer
) -> None:
    portainer.fake.down = True
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = plan(env, n)
        assert rows(env, mid)["nodes.portainer_down"]["params"]["items"] == ["node-example-b"]
        r = env.client.post(f"/api/v1/migrations/{mid}/cancel", json={})
        assert r.status_code in (200, 202, 204), r.text
        leave_portainer(env, n.nb)
        mid = plan(env, n)
        assert "nodes.portainer_down" not in rows(env, mid)


def test_a_stack_portainer_has_elsewhere_is_red(env: Env, portainer: CreatingPortainer) -> None:
    portainer.fake.stacks = [stack_record(5, "example", 3)]
    with ExitStack() as stack:
        n = Nodes(env, stack)
        in_portainer(env)
        leave_portainer(env, n.nb)
        mid = plan(env, n)
        assert rows(env, mid)["recreate.portainer_changed"]["level"] == "red"


def test_the_cleanup_never_deletes_a_stack_that_moved_in_portainer(
    env: Env, portainer: CreatingPortainer
) -> None:
    """B5: a DELETE that names the old environment would take the live stack's record."""
    portainer.fake.stacks = [stack_record(5, "example", 3)]
    with ExitStack() as stack:
        n = Nodes(env, stack)
        inst = in_portainer(env)
        mid = seed(env, n, origin_portainer_stack_id=5, origin_portainer_instance_id=inst, items=[])
        confirmed(env, n, mid)
        assert portainer.deleted == [] and portainer.fake.stacks
        assert env.rows(select(StackMigration.state)) == ["closed"]


@pytest.mark.parametrize(
    ("drift", "warned"),
    [("none", False), ("not_applicable", False), ("newer", True), ("moved", True)],
)
def test_the_definition_differs_only_when_it_does(
    env: Env, portainer: CreatingPortainer, drift: str, warned: bool
) -> None:
    """Seen in the e2e of 23 Dec: yellow for every stack whose definition had been read."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        statement = update(Stack).where(Stack.key == "compose:example")
        change(env, statement.values(definition_drift=drift))
        assert ("recreate.definition_drift" in rows(env, plan(env, n))) is warned
