"""Inventory: chunk assembly and limits, catalogue update (new, unchanged, missing, renamed
standalone container), overrides, locks, database detection, system paths, read scheduling."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Component, Node, NodeInventory, Stack
from ferryway_central.inventory import apply, plain, system_paths
from ferryway_central.inventory.assembly import TTL, Assembler
from ferryway_central.inventory.plain import InventoryError
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.stacks import database
from tests import inventory_fixtures as fx

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


async def _node(session: AsyncSession) -> Node:
    node = Node(name="node-example", status="active", connected=True)
    session.add(node)
    await session.commit()
    return node


def _assemble(node: Node, inv: pb.Inventory) -> apply.Assembled:
    out = Assembler().add(node.id, inv, NOW)
    assert out is not None
    return out


async def _apply(
    session: AsyncSession, node: Node, inv: pb.Inventory, now: datetime = NOW
) -> apply.ApplyResult:
    result = await apply.apply(session, _assemble(node, inv), now)
    await session.commit()
    return result


async def _stacks(session: AsyncSession) -> dict[str, Stack]:
    return {s.key: s for s in await session.scalars(select(Stack))}


async def _components(session: AsyncSession, stack: Stack) -> dict[tuple[str, str], Component]:
    rows = await session.scalars(select(Component).where(Component.stack_id == stack.id))
    return {(c.kind, c.key): c for c in rows}


# --- assembly and limits -----------------------------------------------------------------


def test_chunks_assemble_in_any_order() -> None:
    node_id = Node(name="n", status="active").id
    asm = Assembler()
    parts = []
    for i, name in enumerate(["one", "two", "three"]):
        c = fx.container(name, f"{i:064x}")
        parts.append(
            pb.Inventory(
                inventory_id="inv-x",
                chunk_index=i,
                chunk_count=3,
                stacks=[fx.single_stack(c)],
                host=pb.InventoryHost(docker_root_dir="/var/lib/docker") if i == 0 else None,
            )
        )
    assert asm.add(node_id, parts[2], NOW) is None
    assert asm.add(node_id, parts[0], NOW) is None
    done = asm.add(node_id, parts[1], NOW)
    assert done is not None
    assert [s["name"] for s in done.stacks] == ["one", "two", "three"]
    assert done.host["docker_root_dir"] == "/var/lib/docker"
    assert asm.pending() == 0


def test_chunks_of_another_node_never_complete_a_set() -> None:
    a, b = Node(name="a", status="active").id, Node(name="b", status="active").id
    asm = Assembler()
    asm.add(a, pb.Inventory(inventory_id="inv-x", chunk_index=0, chunk_count=2), NOW)
    assert asm.add(b, pb.Inventory(inventory_id="inv-x", chunk_index=1, chunk_count=2), NOW) is None
    assert asm.pending() == 2


def test_incomplete_set_dropped_after_ttl() -> None:
    node_id = Node(name="n", status="active").id
    asm = Assembler()
    asm.add(node_id, pb.Inventory(inventory_id="inv-x", chunk_count=2, operation_id="op-1"), NOW)
    assert asm.expire(NOW + TTL - timedelta(seconds=1)) == []
    assert asm.expire(NOW + TTL) == [(node_id, "inv-x", "op-1")]


@pytest.mark.parametrize(
    "chunk",
    [
        pb.Inventory(inventory_id="", chunk_count=1),
        pb.Inventory(inventory_id="bad id with spaces", chunk_count=1),
        pb.Inventory(inventory_id="x", chunk_count=2, chunk_index=2),
        pb.Inventory(inventory_id="x", chunk_count=1000),
        pb.Inventory(inventory_id="x", warnings=["w" * 5000]),
        pb.Inventory(inventory_id="x", volumes=[pb.InvVolume(name="v")] * 5001),
    ],
)
def test_invalid_chunks_refused(chunk: pb.Inventory) -> None:
    with pytest.raises(InventoryError):
        Assembler().add(Node(name="n", status="active").id, chunk, NOW)


def test_maps_checked_and_made_plain() -> None:
    """Phase 2: a macvlan network with auxiliary addresses (a ``map<string, string>``) in an
    inventory chunk; iterating a map gives its keys, never messages."""
    pool = pb.IpamPool(subnet="192.0.2.0/24", aux_addresses={"reserved": "192.0.2.2"})
    net = pb.InvNetwork(name="lan", driver="macvlan", parent="eth0", ipam=[pool])
    chunk = pb.Inventory(inventory_id="x", chunk_count=1, networks=[net])
    assembled = Assembler().add(Node(name="n", status="active").id, chunk, NOW)
    assert assembled is not None
    out = plain.plain(net)
    assert out["ipam"][0]["aux_addresses"] == {"reserved": "192.0.2.2"}
    too_long = pb.IpamPool(aux_addresses={"reserved": "x" * 5000})
    bad = pb.Inventory(inventory_id="x", chunk_count=1, networks=[pb.InvNetwork(ipam=[too_long])])
    with pytest.raises(InventoryError):
        Assembler().add(Node(name="n", status="active").id, bad, NOW)


def test_plain_cleans_text_and_names_enums() -> None:
    m = pb.InvMount(type=pb.MOUNT_TYPE_BIND, source="/srv/a\x00b", system_reason="")
    out = plain.plain(m)
    assert out["type"] == "bind"
    assert out["source"] == "/srv/ab"
    assert plain.enum_name(pb.VolumeKind.DESCRIPTOR, pb.VOLUME_KIND_BIND_BACKED) == "bind_backed"
    assert plain.enum_name(pb.DefinitionDrift.DESCRIPTOR, 99) == "unspecified"


# --- system paths -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/", "/"),
        ("/proc", "/proc"),
        ("/proc/1/root", "/proc"),
        ("/sys/fs/cgroup", "/sys"),
        ("/dev/null", "/dev"),
        ("/run/docker.sock", "/run"),
        ("/var/run/docker.sock", "/run"),
        ("/var/run", "/run"),
        ("/etc/localtime", "/etc/localtime"),
        ("/etc/hosts", "/etc/hosts"),
        ("/etc//resolv.conf", "/etc/resolv.conf"),
        ("/var/lib/docker/volumes/x", "/var/lib/docker"),
        ("/process", None),
        ("/system", None),
        ("/device", None),
        ("/running", None),
        ("/etc/hostname.d", None),
        ("/etc", None),
        ("/var/lib/dockerfile", None),
        ("/srv/app", None),
    ],
)
def test_system_paths(path: str, reason: str | None) -> None:
    assert system_paths.system_reason(path) == reason


def test_system_paths_use_docker_root_dir() -> None:
    assert system_paths.system_reason("/data/docker/x", "/data/docker") == "/data/docker"
    assert system_paths.system_reason("/var/lib/docker/x", "/data/docker") is None


# --- database detection -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("image", "service", "expected"),
    [
        ("postgres:18-alpine", "", True),
        ("docker.io/library/postgres@sha256:" + "0" * 64, "", True),
        ("registry.example.test:5000/team/mariadb:11", "", True),
        ("localhost/redis", "", True),
        ("bitnami/postgresql:16", "", True),
        ("timescale/timescaledb-ha:pg17", "", True),
        ("mcr.microsoft.com/mssql/server:2022-latest", "", True),
        ("example/mssql:1", "", False),
        ("postgres-exporter:1", "", True),
        ("prom/postgres-exporter", "", True),
        ("nginx:1.31", "", False),
        ("ghcr.io/example/webapp:1", "", False),
        ("mypostgres:1", "", False),
        ("nginx:1.31", "db", True),
        ("nginx:1.31", "Redis", True),
        ("", "", True),
        ("sha256:" + "a" * 64, "", True),
        ("0123456789ab", "", True),
    ],
)
def test_database_detection(image: str, service: str, expected: bool) -> None:
    assert database.detect([database.ContainerFacts(image, service)]) is expected


def test_database_extra_images() -> None:
    facts = [database.ContainerFacts("example/vectorstore:2")]
    assert database.detect(facts) is False
    assert database.detect(facts, ["vectorstore"]) is True


# --- catalogue update -----------------------------------------------------------------------------


async def test_new_inventory_creates_stacks_and_components(session: AsyncSession) -> None:
    node = await _node(session)
    result = await _apply(session, node, fx.default_inventory())
    stacks = await _stacks(session)
    assert set(stacks) == {"compose:example", "container:tool-example"}
    compose, single = stacks["compose:example"], stacks["container:tool-example"]
    assert compose.kind == "compose" and single.kind == "container"
    assert compose.status == single.status == "present"
    assert compose.has_database_detected is True  # postgres
    assert single.has_database_detected is False
    assert {r.stack_key for r in result.reads} == {"compose:example", "container:tool-example"}

    comps = await _components(session, compose)
    assert ("container", "example-app-1") in comps
    assert comps[("bind", "/srv/example/app/data")].locked_reason is None
    assert comps[("bind", "/srv/example/app/data")].included is True
    sock = comps[("bind", "/run/docker.sock")]
    assert sock.locked_reason == "system_path" and sock.included is False
    assert comps[("volume", "example_pgdata")].locked_reason is None
    assert comps[("volume", "example_nfs")].locked_reason == "network_volume"
    assert ("network", "example_default") in comps
    assert ("image", "postgres:18-alpine") in comps

    scomps = await _components(session, single)
    assert scomps[("bind", "/etc/localtime")].locked_reason == "system_path"
    assert scomps[("volume", "tool-data")].included is True
    assert ("image", "busybox:1.37") in scomps

    inv = await session.scalar(select(NodeInventory))
    assert inv is not None
    assert inv.content["unattached"]["volumes"] == ["orphan_cache"]
    assert inv.excluded_ferryway_containers == 1


async def test_unchanged_inventory_requests_no_read(session: AsyncSession) -> None:
    node = await _node(session)
    first = await _apply(session, node, fx.default_inventory())
    for stack in (await _stacks(session)).values():
        stack.definition_read_at = NOW
        stack.definition_signature = next(
            r.signature for r in first.reads if r.stack_id == stack.id
        )
    await session.commit()
    again = await _apply(
        session, node, fx.default_inventory(inventory_id="inv-2"), NOW + timedelta(minutes=10)
    )
    assert again.reads == []
    later = await _apply(
        session, node, fx.default_inventory(inventory_id="inv-3"), NOW + timedelta(hours=24)
    )
    assert len(later.reads) == 2  # every 24 hours


async def test_config_hash_change_requests_read(session: AsyncSession) -> None:
    node = await _node(session)
    first = await _apply(session, node, fx.default_inventory())
    for stack in (await _stacks(session)).values():
        stack.definition_read_at = NOW
        stack.definition_signature = next(
            r.signature for r in first.reads if r.stack_id == stack.id
        )
    await session.commit()
    app = fx.container(
        "example-app-1", "a" * 64, project="example", service="app", config_hash="hash-new"
    )
    inv = fx.inventory(
        [fx.compose_stack("example", app), fx.single_stack(fx.container("tool-example", "c" * 64))],
        inventory_id="inv-2",
    )
    result = await _apply(session, node, inv, NOW + timedelta(minutes=10))
    assert [r.stack_key for r in result.reads] == ["compose:example"]


async def test_absent_stack_becomes_missing_and_returns(session: AsyncSession) -> None:
    node = await _node(session)
    await _apply(session, node, fx.default_inventory())
    only_single = fx.inventory(
        [fx.single_stack(fx.container("tool-example", "c" * 64))], inventory_id="inv-2"
    )
    result = await _apply(session, node, only_single)
    assert result.stacks_missing == 1
    stacks = await _stacks(session)
    assert stacks["compose:example"].status == "missing"
    comps = await _components(session, stacks["compose:example"])
    assert not any(c.present for c in comps.values())
    await _apply(session, node, fx.default_inventory(inventory_id="inv-3"))
    session.expire_all()
    stacks = await _stacks(session)
    assert stacks["compose:example"].status == "present"
    assert len(stacks) == 2


async def test_renamed_standalone_container_keeps_its_stack(session: AsyncSession) -> None:
    node = await _node(session)
    await _apply(session, node, fx.default_inventory())
    before = (await _stacks(session))["container:tool-example"]
    comps = await _components(session, before)
    comps[("volume", "tool-data")].included_override = False
    before.has_database_override = True
    await session.commit()
    renamed = fx.container("tool-renamed", "c" * 64, mounts=[fx.volume("tool-data", "/data")])
    await _apply(session, node, fx.inventory([fx.single_stack(renamed)], inventory_id="inv-2"))
    session.expire_all()
    stacks = await _stacks(session)
    assert "container:tool-example" not in stacks
    after = stacks["container:tool-renamed"]
    assert after.id == before.id and after.name == "tool-renamed"
    assert after.has_database_override is True
    comps = await _components(session, after)
    assert comps[("volume", "tool-data")].included_override is False
    assert comps[("container", "tool-renamed")].present
    assert comps[("container", "tool-example")].present is False


async def test_overrides_survive_rediscovery_and_locks_are_recomputed(
    session: AsyncSession,
) -> None:
    node = await _node(session)
    await _apply(session, node, fx.default_inventory())
    stack = (await _stacks(session))["compose:example"]
    comps = await _components(session, stack)
    comps[("bind", "/srv/example/app/data")].included_override = False
    comps[("image", "postgres:18-alpine")].included_override = False
    await session.commit()
    await _apply(session, node, fx.default_inventory(inventory_id="inv-2"))
    session.expire_all()
    comps = await _components(session, (await _stacks(session))["compose:example"])
    assert comps[("bind", "/srv/example/app/data")].included is False
    assert comps[("image", "postgres:18-alpine")].included is False
    assert comps[("bind", "/run/docker.sock")].locked_reason == "system_path"


async def test_central_locks_system_binds_the_agent_did_not_flag(session: AsyncSession) -> None:
    node = await _node(session)
    c = fx.container("probe", "d" * 64, mounts=[fx.bind("/proc", "/host/proc", system=False)])
    await _apply(session, node, fx.inventory([fx.single_stack(c)]))
    comps = await _components(session, (await _stacks(session))["container:probe"])
    assert comps[("bind", "/proc")].locked_reason == "system_path"
    assert comps[("bind", "/proc")].summary["system_reason"] == "/proc"


async def test_invalid_stack_keys_skipped(session: AsyncSession) -> None:
    node = await _node(session)
    c = fx.container("web", "e" * 64)
    bad = pb.InvStack(
        key="compose:other", kind=pb.STACK_KIND_SINGLE_CONTAINER, name="web", containers=[c]
    )
    result = await _apply(session, node, fx.inventory([bad]))
    assert result.skipped == ["invalid_stack_key"]
    assert await _stacks(session) == {}


async def test_one_off_containers_do_not_change_the_signature() -> None:
    app = fx.container("a-1", "1" * 64, project="p", service="app")
    run = fx.container(
        "a-run", "2" * 64, project="p", service="app", oneoff=True, config_hash="other"
    )
    a = apply.signature("compose", [plain.plain(app)])
    b = apply.signature("compose", [plain.plain(app), plain.plain(run)])
    assert a == b
    # Scaling a service (a second container with the same config hash) changes it.
    app2 = fx.container("a-2", "3" * 64, project="p", service="app")
    assert apply.signature("compose", [plain.plain(app), plain.plain(app2)]) != a


async def test_bind_backed_volume_over_a_system_path_is_locked(session: AsyncSession) -> None:
    node = await _node(session)
    c = fx.container(
        "vol-tool", "d" * 64, mounts=[fx.volume("rootfs", "/host"), fx.volume("ok", "/ok")]
    )
    inv = fx.inventory(
        [fx.single_stack(c)],
        volumes=[
            pb.InvVolume(
                name="rootfs", driver="local", kind=pb.VOLUME_KIND_BIND_BACKED, bind_device="/"
            ),
            pb.InvVolume(
                name="ok", driver="local", kind=pb.VOLUME_KIND_BIND_BACKED, bind_device="/srv/data"
            ),
        ],
    )
    await _apply(session, node, inv)
    comps = await _components(session, (await _stacks(session))["container:vol-tool"])
    assert comps[("volume", "rootfs")].locked_reason == "system_path"
    assert comps[("volume", "rootfs")].summary["system_reason"] == "/"
    assert comps[("volume", "ok")].locked_reason is None


async def _read_done(session: AsyncSession, result: apply.ApplyResult) -> None:
    for stack in (await _stacks(session)).values():
        stack.definition_read_at = NOW
        for r in result.reads:
            if r.stack_id == stack.id:
                stack.definition_signature = r.signature
    await session.commit()


async def test_renamed_standalone_container_is_read_again(session: AsyncSession) -> None:
    node = await _node(session)
    await _read_done(session, await _apply(session, node, fx.default_inventory()))
    renamed = fx.container("tool-renamed", "c" * 64)
    inv = fx.inventory([fx.single_stack(renamed)], inventory_id="inv-2")
    result = await _apply(session, node, inv, NOW + timedelta(minutes=10))
    assert [r.stack_key for r in result.reads] == ["container:tool-renamed"]


def _singles(*pairs: tuple[str, str], inventory_id: str) -> pb.Inventory:
    return fx.inventory(
        [fx.single_stack(fx.container(name, cid)) for name, cid in pairs],
        inventory_id=inventory_id,
    )


async def test_standalone_identity_follows_the_container_id(session: AsyncSession) -> None:
    node = await _node(session)
    await _apply(session, node, _singles(("a", "1" * 64), ("b", "2" * 64), inventory_id="i1"))
    first = {k: s.id for k, s in (await _stacks(session)).items()}
    # Swap in one inventory: a <-> b.
    await _apply(session, node, _singles(("a", "2" * 64), ("b", "1" * 64), inventory_id="i2"))
    swapped = {k: s.id for k, s in (await _stacks(session)).items()}
    assert swapped["container:a"] == first["container:b"]
    assert swapped["container:b"] == first["container:a"]
    # Chain in one inventory: b -> c and a -> b (each ID keeps its stack).
    await _apply(session, node, _singles(("b", "2" * 64), ("c", "1" * 64), inventory_id="i3"))
    chained = {k: s.id for k, s in (await _stacks(session)).items()}
    assert chained["container:b"] == first["container:b"]  # ID 2
    assert chained["container:c"] == first["container:a"]  # ID 1
    assert "container:a" not in chained


async def test_rename_onto_the_name_of_a_missing_stack(session: AsyncSession) -> None:
    node = await _node(session)
    await _apply(session, node, _singles(("old", "1" * 64), inventory_id="i1"))
    await _apply(session, node, _singles(("live", "2" * 64), inventory_id="i2"))
    stacks = await _stacks(session)
    old_id, live_id = stacks["container:old"].id, stacks["container:live"].id
    assert stacks["container:old"].status == "missing"
    # The live container is renamed to the name of the missing stack: it keeps its own stack.
    await _apply(session, node, _singles(("old", "2" * 64), inventory_id="i3"))
    stacks = await _stacks(session)
    assert stacks["container:old"].id == live_id and stacks["container:old"].status == "present"
    moved = stacks["container:old@" + "1" * 12]
    assert moved.id == old_id and moved.status == "missing"
    # A container recreated with the same name (new ID) keeps the stack by name.
    await _apply(session, node, _singles(("old", "3" * 64), inventory_id="i4"))
    assert (await _stacks(session))["container:old"].id == live_id


async def test_older_inventory_arriving_late_is_not_applied(session: AsyncSession) -> None:
    node = await _node(session)
    newer = fx.default_inventory()
    newer.taken_at_unix_ms += 60_000
    await _apply(session, node, newer)
    older = fx.inventory(
        [fx.single_stack(fx.container("tool-example", "c" * 64))], inventory_id="inv-old"
    )
    result = await _apply(session, node, older, NOW + timedelta(seconds=5))
    assert result.stale and result.reads == []
    assert (await _stacks(session))["compose:example"].status == "present"
    # Much later (an agent clock stepped back), it is applied.
    result = await _apply(session, node, older, NOW + timedelta(minutes=10))
    assert not result.stale


async def test_repeated_failed_reads_back_off(session: AsyncSession) -> None:
    node = await _node(session)
    first = await _apply(session, node, fx.default_inventory())
    sig = {r.stack_id: r.signature for r in first.reads}
    for stack in (await _stacks(session)).values():
        stack.definition_attempt_at = NOW
        stack.definition_attempt_signature = sig[stack.id]
        stack.definition_failed_reads = apply.MAX_FAILED_READS
    await session.commit()
    result = await _apply(
        session, node, fx.default_inventory(inventory_id="i2"), NOW + timedelta(minutes=10)
    )
    assert result.reads == []
    result = await _apply(
        session, node, fx.default_inventory(inventory_id="i3"), NOW + timedelta(hours=24)
    )
    assert len(result.reads) == 2
    # A changed signature is read at once.
    stack = (await _stacks(session))["compose:example"]
    stack.definition_attempt_at = NOW + timedelta(hours=24)
    await session.commit()
    app = fx.container("example-app-1", "a" * 64, project="example", service="app", config_hash="x")
    inv = fx.inventory([fx.compose_stack("example", app)], inventory_id="i4")
    result = await _apply(session, node, inv, NOW + timedelta(hours=24, minutes=10))
    assert [r.stack_key for r in result.reads] == ["compose:example"]
