"""Pure parts of the migration (phase 2): fact-to-row mapping of the checks, acceptance after a
rerun, the verdict, the ``can`` flags, the ledger, and retention of hot, pending and image
copies. Every value is invented."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.maintenance import plan as plans
from ferryway_central.migration import checks as ck
from ferryway_central.migration import plan as mp
from ferryway_central.migration import routes
from ferryway_central.migration.specs import with_parent
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
MIG = "01930000-0000-7000-8000-0000000000a1"
RETRY = "01930000-0000-7000-8000-0000000000a2"


def rows_of(facts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {ck.row_id(r): r for r in ck.build(facts)}


def arrival(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "failure": "none",
        "platform": "linux/amd64",
        "ports": [],
        "networks": [],
        "interfaces": ["eth0", "eth1"],
        "images": [],
        "names": [],
        "paths": [],
        "filesystems": [],
    }
    return {**base, **kw}


SOURCE = {
    "failure": "none",
    "platform": "linux/amd64",
    "images": [
        {
            "reference": "registry.example.test/team/web:2.1",
            "repo_digests": ["registry.example.test/team/web@sha256:aaa"],
            "size_bytes": 1000,
            "matches_containers": True,
        },
        {
            "reference": "local/app:dev",
            "repo_digests": [],
            "size_bytes": 500,
            "matches_containers": True,
            "containers": ["example-worker-1", "example-app-1"],
        },
        {
            "reference": "local/rebuilt:1",
            "repo_digests": [],
            "size_bytes": 5,
            "matches_containers": False,
        },
    ],
    "fixed_addresses": [{"container": "app", "network": "lan", "ipv4": "192.0.2.20"}],
}


def test_ports_holders_map_to_levels() -> None:
    port = {"host_ip": "", "host_port": 8080, "protocol": "tcp"}
    for holder, outcome, level in (
        ("listener", "taken", "red"),
        ("container_running", "taken", "red"),
        ("container_restarts", "taken", "red"),
        ("address_missing", "address_missing", "red"),
        ("container_stopped", "stopped_container", "yellow"),
        ("not_available", "not_available", "yellow"),
    ):
        rows = rows_of({"arrival": arrival(ports=[{"port": port, "holder": holder}])})
        assert rows[f"ports.{outcome}"]["level"] == level, holder
        assert "ports.free" not in rows
        # The subject as the web texts read it: {port, protocol} (no address bound here).
        item = rows[f"ports.{outcome}"]["params"]["items"][0]
        assert (item["port"], item["protocol"], "host_ip" in item) == (8080, "tcp", False), item
    rows = rows_of({"arrival": arrival(ports=[{"port": port, "holder": "none"}])})
    assert rows["ports.free"]["level"] == "green"


def test_images_rows() -> None:
    images = [
        {
            "reference": "registry.example.test/team/web:2.1",
            "availability": "pullable",
            "registry_digest": "sha256:aaa",
        },
        {"reference": "local/app:dev", "availability": "not_pullable"},
        {"reference": "local/rebuilt:1", "availability": "not_pullable"},
        {"reference": "gone:1", "availability": "not_pullable"},
    ]
    chosen = {"choices": {"images_from": "registry"}}  # the owner's other choice
    rows = rows_of({"source": SOURCE, "arrival": arrival(images=images), **chosen})
    assert rows["images.pullable"]["level"] == "green"
    assert rows["images.copy"]["level"] == "yellow"
    assert rows["images.copy"]["params"]["items"] == [
        {
            "reference": "local/app:dev",
            "size": 500,
            "services": ["example-app-1", "example-worker-1"],
        }
    ]
    assert rows["images.changed_locally"]["level"] == "red"
    assert rows["images.unavailable"]["params"]["items"] == ["gone:1"]
    # The tag moved in the registry: copied, not pulled (owner question 28).
    moved = [dict(images[0], registry_digest="sha256:bbb")]
    rows = rows_of({"source": SOURCE, "arrival": arrival(images=moved), **chosen})
    assert rows["images.tag_moved"]["level"] == "yellow"
    # A local tag on the arrival node: in use is red, otherwise yellow (owner question 29).
    present = [{"reference": "local/app:dev", "availability": "not_pullable", "present": True}]
    assert rows_of({"source": SOURCE, "arrival": arrival(images=present)})["images.tag_exists"]
    used = [dict(present[0], used_by=["other-1"])]
    assert (
        rows_of({"source": SOURCE, "arrival": arrival(images=used)})["images.tag_in_use"]["level"]
        == "red"
    )
    facts = arrival(images=images)
    assert ck.images_to_copy(SOURCE, facts, from_registry=True) == ["local/app:dev"]
    # By default the downloadable one is copied too, and there is nothing to accept.
    web = "registry.example.test/team/web:2.1"
    assert ck.images_to_copy(SOURCE, facts) == ["local/app:dev", web]
    assert rows_of({"source": SOURCE, "arrival": facts})["images.copy"]["level"] == "green"


def test_an_image_pinned_by_digest_is_never_copied() -> None:
    """F20: its archive carries no name, so neither engine knows the reference after a load."""
    ref = "registry.example.test/team/web@sha256:" + "a" * 64
    source = {**SOURCE, "images": [dict(SOURCE["images"][0], reference=ref)]}
    for state, outcome, level in (
        ({"availability": "not_pullable"}, "digest_unavailable", "red"),
        ({"availability": "registry_unreachable"}, "digest_unavailable", "red"),
        ({"availability": "pullable"}, "pullable", "green"),
        # A digest names one content only: the image on the arrival node is the same one.
        ({"availability": "not_pullable", "present": True}, "present", "green"),
        ({"availability": "not_pullable", "present": True, "used_by": ["x"]}, "present", "green"),
    ):
        facts = arrival(images=[{"reference": ref, **state}])
        rows = rows_of({"source": source, "arrival": facts})
        assert rows[f"images.{outcome}"]["level"] == level, state
        assert ck.images_to_copy(source, facts) == []


def test_the_network_is_created_on_the_parent_the_agent_checked() -> None:
    """F19: the rule about VLAN numbers is the agent's; its answer goes into the create."""
    options = {"parent": "eth0.50"}
    spec = pb.RestoreNetworkCreateParams(name="lan", driver="macvlan", options=options)
    facts = arrival(networks=[{"name": "lan", "parent": "enp3s0.50"}])
    for choice in ("enp3s0", "enp3s0.50"):
        got = with_parent(spec, choice, facts)
        assert got is not None and got.options["parent"] == "enp3s0.50"
    assert spec.options["parent"] == "eth0.50"
    got = with_parent(spec, None, facts)
    assert got is not None and got.options["parent"] == "eth0.50"
    # A choice the agent has not checked is never guessed.
    assert with_parent(spec, "enp3s0", arrival()) is None


def test_networks_macvlan_and_choices() -> None:
    nets = [
        {
            "name": "lan",
            "status": "absent",
            "parent_status": "missing",
            "parent": "enp3s0",
            "addresses_probeable": True,
        },
        {
            "name": "front",
            "status": "conflict",
            "differences": ["subnet"],
            "parent_status": "not_applicable",
        },
        {"name": "shared", "status": "labels_differ", "parent_status": "not_applicable"},
    ]
    rows = rows_of({"source": SOURCE, "arrival": arrival(networks=nets)})
    assert rows["macvlan.parent_missing"]["level"] == "red"
    # The picker reads the candidates of each network from its item (web contract).
    assert rows["macvlan.parent_missing"]["params"]["items"] == [
        {"network": "lan", "parent": "enp3s0", "candidates": ["eth0", "eth1"]}
    ]
    assert rows["networks.conflict"]["params"]["items"] == [
        {"network": "front", "settings": ["subnet"]}
    ]
    assert rows["networks.labels_differ"]["level"] == "yellow"
    # One the user made by hand on both nodes: Docker chose both subnets, nothing depends on them.
    auto = {"spec": {"name": "front"}, "external": True, "docker_subnet": True}
    known = {**SOURCE, "networks": [auto]}
    there = dict(nets[1], differences=["ipam"])
    rows2 = rows_of({"source": known, "arrival": arrival(networks=[there])})
    assert rows2["networks.other_subnet"]["level"] == "yellow"
    assert rows2["networks.other_subnet"]["params"]["items"] == ["front"]
    there = dict(nets[1], differences=["ipam", "internal"])
    rows2 = rows_of({"source": known, "arrival": arrival(networks=[there])})
    assert rows2["networks.conflict"]["level"] == "red"
    assert ck.verdict([rows["macvlan.parent_missing"]], []) == "macvlan_choice_missing"
    # With the user's choice the arrival check answers "present": green, a note.
    chosen = [dict(nets[0], parent_status="present", parent="eth1")]
    rows = rows_of(
        {
            "source": SOURCE,
            "arrival": arrival(networks=chosen),
            "choices": {"macvlan_parents": {"lan": "eth1"}},
        }
    )
    assert rows["macvlan.chosen"]["level"] == "green"
    assert rows["macvlan.addresses_kept"]["level"] == "green"
    assert rows["macvlan.addresses_kept"]["params"]["items"] == [
        {"network": "lan", "ips": ["192.0.2.20"]}
    ]
    no_probe = [dict(chosen[0], addresses_probeable=False)]
    rows = rows_of({"source": SOURCE, "arrival": arrival(networks=no_probe)})
    assert rows["macvlan.not_probeable"]["level"] == "yellow"


def test_an_item_without_a_size_is_never_enough_space() -> None:
    """F16: the size of a volume could not be read; it used to count as 0 bytes, green."""
    fs = {"items": ["volume:v", "volume:w"], "need_bytes": 10, "free_bytes": 10**12}
    source = {
        **SOURCE,
        "items": [
            {"kind": "volume", "name": "v", "measured": False},
            {"kind": "volume", "name": "w", "measured": True, "bytes": 10},
        ],
    }
    items = [
        {"kind": "volume", "source": "v", "target": "v", "size": None},
        {"kind": "volume", "source": "w", "target": "w", "size": 10},
    ]
    facts = {"source": source, "arrival": arrival(filesystems=[dict(fs, measured=True)])}
    rows = rows_of({**facts, "items": items})
    assert rows["disk.unknown"]["level"] == "yellow"
    assert rows["disk.unknown"]["params"]["items"] == ["volume:v"]
    assert rows["disk.enough"]["params"]["items"] == ["volume:w"]
    # A size an earlier check measured still counts.
    known = [dict(items[0], size=5), items[1]]
    assert "disk.unknown" not in rows_of({**facts, "items": known})
    # Not even the known part fits: still red, for every item of that file system.
    full = arrival(filesystems=[dict(fs, measured=True, free_bytes=5)])
    rows = rows_of({"source": source, "arrival": full, "items": items})
    assert rows["disk.short"]["params"]["items"] == fs["items"]


def test_disk_margin() -> None:
    need = 10 * 1024**3
    wanted = ck.need_with_margin(need)
    assert wanted == need + need // 10 + 1024**3
    fs = {"items": ["volume:v"], "need_bytes": need, "measured": True}
    rows = rows_of({"arrival": arrival(filesystems=[dict(fs, free_bytes=wanted - 1)])})
    assert rows["disk.short"]["level"] == "red"
    # The texts read the sizes from the row's params and the subjects from its items.
    assert rows["disk.short"]["params"] == {
        "items": ["volume:v"],
        "free": wanted - 1,
        "need": need,
        "margin": wanted - need,
    }
    rows = rows_of({"arrival": arrival(filesystems=[dict(fs, free_bytes=wanted)])})
    assert rows["disk.enough"]["level"] == "green"
    assert rows["disk.enough"]["params"]["free"] == wanted
    rows = rows_of({"arrival": arrival(filesystems=[dict(fs, measured=False)])})
    assert rows["disk.unknown"]["level"] == "yellow"


def test_ledger_levels_for_names_and_binds() -> None:
    names = [
        {"kind": "volume", "name": "v1", "status": "volume_own", "own_migration_id": MIG},
        {"kind": "volume", "name": "v2", "status": "volume_own", "own_migration_id": RETRY},
        {"kind": "volume", "name": "v3", "status": "volume_not_empty"},
        {"kind": "volume", "name": "v4", "status": "volume_empty"},
        {"kind": "project", "name": "compose:x", "status": "taken"},
    ]
    paths = [
        {"path": "/srv/a", "status": "own"},
        {"path": "/srv/b", "status": "own"},
        {"path": "/srv/c", "status": "non_empty"},
        {"path": "/srv/d", "status": "absent"},
        {"path": "/var/run/docker.sock", "status": "absent"},
        {"path": "/srv/file.conf", "status": "absent"},
    ]
    facts = {
        "arrival": arrival(names=names, paths=paths),
        "own_ids": [MIG],
        "retry_ids": [RETRY],
        "own_paths": ["/srv/a"],
        "retry_paths": ["/srv/b"],
        "retry_at": "2026-12-10T10:00:00+00:00",
        "system_binds": ["/var/run/docker.sock"],
        "file_binds": ["/srv/file.conf"],
    }
    rows = rows_of(facts)
    assert rows["names.own"]["level"] == "green"
    assert rows["names.earlier_attempt"]["level"] == "yellow"
    assert rows["names.reusable"]["level"] == "green"
    taken = rows["names.taken"]["params"]["items"]
    assert {t["name"] for t in taken} == {"v3", "compose:x"}
    assert rows["binds.own"]["params"]["items"] == ["/srv/a"]
    assert rows["binds.earlier_attempt"]["params"]["date"] == "2026-12-10T10:00:00+00:00"
    assert rows["binds.not_empty"]["params"]["items"] == ["/srv/c"]
    assert rows["binds.create"]["params"]["items"] == ["/srv/d"]
    assert rows["binds.system_missing"]["level"] == "yellow"
    assert rows["binds.file_bind"]["level"] == "red"


def test_catalog_rows() -> None:
    rows = rows_of(
        {
            "admin": False,
            "held": True,
            "nodes": [("unreachable", "node-example")],
            "agent_too_old": ["node-example-b"],
            "busy": ["restore_open"],
            "backup_waiting": True,
            "running": False,
            "repository": "check_failed",
            "copy": {"outcome": "database_none"},
            "items": [{"kind": "volume", "source": "v", "excluded": True}],
            "route": "agent_description",
            "route_reason": "portainer_not_expressible",
            "platforms": ("linux/amd64", "linux/arm64"),
            "arrival": arrival(platform="linux/arm64"),
            "source": {"failure": "none", "platform": "linux/amd64"},
        }
    )
    for rid in ("role.not_admin", "recovery_hold.held", "nodes.unreachable", "agent.too_old"):
        assert rows[rid]["level"] == "red", rid
    assert rows["architecture.different"]["level"] == "red"
    assert rows["architecture.different"]["params"] == {
        "from_arch": "linux/amd64",
        "to_arch": "linux/arm64",
    }
    for rid in (
        "stack_busy.backup_waiting",
        "stack_running.not_running",
        "repository.check_failed",
        "copy_source.database_none",
        "recreate.agent_route",
        "recreate.definition_docker",
    ):
        assert rows[rid]["level"] == "yellow", rid
    assert rows["items.excluded_copied"]["level"] == "green"


def test_merge_drops_acceptance_of_changed_rows() -> None:
    one = {"reference": "local/app:dev", "size_bytes": 500, "matches_containers": True}
    two = {"reference": "local/two:1", "size_bytes": 7, "matches_containers": True}

    def state(ref: str) -> dict[str, Any]:
        return {"reference": ref, "availability": "not_pullable"}

    first = ck.build(
        {
            "source": {"images": [one]},
            "arrival": arrival(images=[state(one["reference"])]),
            "choices": {"images_from": "registry"},
        }
    )
    rows, accepted = ck.merge(None, first, ["images.copy"])
    assert accepted == ["images.copy"] and ck.verdict(rows, accepted) is None
    same, accepted = ck.merge(rows, first, accepted)
    assert accepted == ["images.copy"] and not any(r["changed"] for r in same)
    second = ck.build(
        {
            "source": {"images": [one, two]},
            "arrival": arrival(images=[state(one["reference"]), state(two["reference"])]),
            "choices": {"images_from": "registry"},
        }
    )
    changed, accepted = ck.merge(same, second, accepted)
    row = next(r for r in changed if ck.row_id(r) == "images.copy")
    assert row["changed"] and accepted == []
    assert ck.verdict(changed, accepted) == "warnings_not_accepted"


def test_can_flags() -> None:
    f = mp.can_flags("precopied", admin=True, held=False)
    assert f["switch"] and f["precopy"] and f["cancel"] and f["check"] and not f["confirm"]
    assert not any(mp.can_flags("precopied", admin=False, held=False).values())
    held = mp.can_flags("rollback_failed", admin=True, held=True)
    assert held["start_origin"] and sum(held.values()) == 1
    assert not mp.can_flags("precopied", admin=True, held=True)["switch"]
    switching = mp.can_flags("switching", admin=True, held=False, step="data")
    assert switching["cancel"]
    assert not mp.can_flags("switching", admin=True, held=False, step="recreate", create_sent=True)[
        "cancel"
    ]
    waiting = mp.can_flags(
        "switching",
        admin=True,
        held=False,
        step="recreate",
        create_sent=True,
        phase="waiting_portainer",
    )
    assert waiting["cancel"] and waiting["portainer_retry"]
    pending = mp.can_flags("pending_confirmation", admin=True, held=False, unknown_child=True)
    assert pending["return"] and not pending["confirm"] and not pending["close"]
    assert mp.can_flags("pending_confirmation", admin=True, held=False, origin_lost=True)["close"]
    assert mp.can_flags("returned", admin=True, held=False, has_prepared=True)["remove_prepared"]
    assert not mp.can_flags("closed", admin=True, held=False, has_prepared=True)["remove_prepared"]


def test_ledger_and_reminder() -> None:
    ledger = mp.ledger_add(None, "volume", "v", created=True, filled=False, at=NOW)
    ledger = mp.ledger_add(ledger, "volume", "v", created=False, filled=True, at=NOW)
    assert ledger == [
        {"kind": "volume", "name": "v", "created": True, "filled": True, "at": NOW.isoformat()}
    ]
    assert mp.ledger_names(ledger, "volume", filled=True) == ["v"]
    assert mp.ledger_remove(ledger, [("volume", "v")]) == []
    out = mp.reminder(
        old_address=None,
        new_address="192.0.2.30",
        ports=[{"port": 80, "protocol": "tcp"}],
        fixed=[],
    )
    assert out["old_address"] is None and out["ports"] == [{"port": 80, "protocol": "tcp"}]
    assert mp.waiting_days("pending_confirmation", NOW - timedelta(days=8), NOW) == 8


def _copy(**kw: Any) -> BackupCopy:
    base: dict[str, Any] = {
        "id": UUID(int=len(kw) + hash(tuple(sorted(kw))) % 1000),
        "kind": "migration",
        "status": "ok",
        "complete": True,
        "pinned": False,
        "definition_only": False,
        "hot": False,
        "migration_id": None,
        "image_refs": None,
        "retention_time": NOW,
        "created_at": NOW,
    }
    return SimpleNamespace(**{**base, **kw})  # type: ignore[return-value]


def test_retention_records_and_image_rule() -> None:
    mig = UUID(MIG)
    hot = _copy(id=UUID(int=1), hot=True, migration_id=mig)
    record = plans.record_of(hot, False, frozenset({mig}))
    assert record is not None and record.hot and record.migration_pending
    record = plans.record_of(hot, False, frozenset())
    assert record is not None and record.hot and not record.migration_pending
    image = _copy(id=UUID(int=2), kind="image", image_refs=[{"reference": "local/app:dev"}])
    assert plans.record_of(image, False) is None
    older = _copy(
        id=UUID(int=3),
        kind="image",
        image_refs=[{"reference": "local/app:dev"}],
        created_at=NOW - timedelta(days=1),
    )
    unused = _copy(id=UUID(int=4), kind="image", image_refs=[{"reference": "old/thing:1"}])
    pending = _copy(
        id=UUID(int=5), kind="image", image_refs=[{"reference": "old/x:1"}], migration_id=mig
    )
    gone, kept = plans.image_forget(
        [image, older, unused, pending], frozenset({mig}), frozenset({"local/app:dev"})
    )
    assert sorted(gone) == sorted([older.id, unused.id])
    assert set(kept) == {image.id, pending.id}
    gone, kept = plans.image_forget([image, older], frozenset(), None)
    assert gone == [] and set(kept) == {image.id, older.id}


def test_return_and_confirmed_final_copies_follow_the_normal_rules() -> None:
    """A migration copy named in ``regular`` (the final copy of a confirmed migration, the copy
    made before "back to the old node") counts as a manual copy: kept by the normal rules,
    not forgotten as soon as its migration is final."""
    from ferryway_central.maintenance.settings import PolicyCounts
    from ferryway_central.retention import CopyKind as PlanKind

    final = _copy(id=UUID(int=11), migration_id=UUID(MIG), created_at=NOW)
    record = plans.record_of(final, False, frozenset(), frozenset({final.id}))
    assert record is not None and record.kind is PlanKind.MANUAL and not record.hot
    older = _copy(id=UUID(int=12), kind="scheduled", created_at=NOW - timedelta(days=1))
    newer = _copy(id=UUID(int=13), kind="scheduled", created_at=NOW + timedelta(hours=1))
    copies = [older, final, newer]
    for copy in copies:
        copy.retention_time = copy.created_at
    policy = PolicyCounts(keep_last=3, daily=0, weekly=0, monthly=0)
    zone: Any = UTC
    view = plans.build_plan(
        copies, policy, now=NOW, tz=zone, in_use=set(), regular=frozenset({final.id})
    )
    assert view.forget == []
    # Not regular: a copy of a final migration is forgotten at once.
    view = plans.build_plan(copies, policy, now=NOW, tz=zone, in_use=set())
    assert view.forget == [final.id]


def test_arrival_stop_flag() -> None:
    f = mp.can_flags("rollback_failed", admin=True, held=False)
    assert f["arrival_stop"] and f["start_origin"]
    busy = mp.can_flags("rollback_failed", admin=True, held=False, standalone_open=True)
    assert not busy["arrival_stop"] and not busy["start_origin"]
    held = mp.can_flags("rollback_failed", admin=True, held=True)
    assert held["start_origin"] and not held["arrival_stop"]
    assert not mp.can_flags("rolled_back", admin=True, held=False)["arrival_stop"]


def test_a_move_takes_the_old_nodes_images() -> None:
    """Owner, 31 Dec: the same local images, also when the new node could download them."""
    ref = "registry.example.test/team/web:2.1"
    source = {
        "images": [
            {
                "reference": ref,
                "image_id": "sha256:" + "1" * 64,
                "repo_digests": ["registry.example.test/team/web@sha256:aaa"],
                "matches_containers": True,
            }
        ]
    }

    def outcome(**state: Any) -> str:
        facts = {"images": [{"reference": ref, "availability": "pullable", **state}]}
        return ck.image_outcomes(source, facts)[ref]

    there = {"present": True, "present_image_id": "sha256:" + "2" * 64}
    same = ["registry.example.test/team/web@sha256:aaa"]
    other = ["registry.example.test/team/web@sha256:bbb"]
    assert outcome(registry_digest="sha256:aaa") == "copy"
    assert outcome(registry_digest="sha256:bbb") == "copy"
    # Another image store gives the same image another id: its digest tells.
    assert outcome(**there, present_repo_digests=same, used_by=["x"]) == "present"
    assert outcome(**there, present_repo_digests=other) == "tag_exists"
    assert outcome(**there, present_repo_digests=other, used_by=["x"]) == "tag_in_use"
    facts = {"images": [{"reference": ref, "availability": "pullable"}]}
    assert ck.image_outcomes(source, facts, from_registry=True)[ref] == "pullable"


@pytest.mark.parametrize(
    ("line", "forced"),
    [
        ("pull_policy: always", True),
        ('"pull_policy": "daily"', True),
        ("pull_policy: every_12h # often", True),
        ("pull_policy: build", True),
        ("pull_policy: ${POLICY:-missing}", True),
        ("pull_policy: missing", False),
        ("pull_policy: 'if_not_present'", False),
        ("pull_policy: never", False),
        ("# pull_policy: always", False),
        ("image: example/pull_policy:always", False),
    ],
)
def test_a_definition_that_insists_on_downloading(line: str, forced: bool) -> None:
    text = f"services:\n  app:\n    image: example/app:1\n    {line}\n"
    assert routes.insists({"portainer": {"file": text}}) is forced
    changed = routes.without_downloads(text)
    assert (changed != text) is forced
    assert routes.insists({"portainer": {"file": changed}}) is False
