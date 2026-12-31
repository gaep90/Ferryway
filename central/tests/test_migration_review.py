# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""The last defects of the phase 2 review on the central's side: run-once containers at the
confirmation, network settings kept sealed, what an ``image.export`` may claim, the disk check
after a pre-copy, items a round leaves out, the texts of a blocked undo, what stays on the old
node. Fake agents; every value is invented."""

import base64
import json
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.migration import checks as ck
from ferryway_central.migration import copies as mc
from ferryway_central.migration import model as mm
from ferryway_central.migration import plan as mp
from ferryway_central.migration.service import MigrationService
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.arrival_fixtures import Arrival
from tests.migration_fixtures import (
    REFS,
    arrival_check,
    copy_answer,
    export_answer,
    snap,
    source_check,
)
from tests.migration_seed import DATA, KEY, VOLUME, go_on, seed, seed_running
from tests.restore_fixtures import default_answer, ok
from tests.stage4 import WORKDIR
from tests.stage6 import META, call, runtime_of
from tests.test_migration_arrival import change, ended, first, precopy, rows_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    accept_all,
    c,
    env,
    post_pumping,
    pump,
)
from tests.test_migration_safety import _not_healthy_check

URL = "/api/v1/migrations"
GIB = 1024**3
APP = "registry.example.test/team/app:1"
ID_1, ID_2, ID_3 = ("sha256:" + n * 64 for n in "123")


def rows(facts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {ck.row_id(r): r for r in ck.build(facts)}


def the_row(env: Env) -> StackMigration:
    [row] = env.rows(select(StackMigration))
    assert isinstance(row, StackMigration)
    return row


# --- the disk check (F31) ---------------------------------------------------------------------


def disk(free: int, **facts: Any) -> dict[str, dict[str, Any]]:
    """100 GiB of volume, 2 GiB of folder and two images, on one file system."""
    source = {
        "images": [
            {"reference": APP, "image_id": ID_1, "size_bytes": 3 * GIB, "matches_containers": True},
            {"reference": "local/app:dev", "image_id": ID_2, "size_bytes": 5 * GIB},
        ]
    }
    arrival = {
        "images": [
            {"reference": APP, "availability": "pullable"},
            {"reference": "local/app:dev", "availability": "not_pullable"},
        ],
        "names": [{"kind": "volume", "name": "v", "status": facts.pop("volume", "volume_own")}],
        "paths": [{"path": "/srv/b", "status": facts.pop("folder", "own")}],
        "filesystems": [
            {
                "items": ["volume:v", "bind:/srv/b", f"image:{APP}", "image:local/app:dev"],
                "need_bytes": (100 + 2 + 6 + 10) * GIB,
                "free_bytes": free,
                "measured": True,
            }
        ],
    }
    items = [
        {"kind": "volume", "source": "v", "target": "v", "size": 100 * GIB},
        {"kind": "bind", "source": "/srv/b", "target": "/srv/b", "size": 2 * GIB},
    ]
    facts.setdefault("choices", {"images_from": "registry"})
    return rows({"source": source, "arrival": arrival, "items": items, **facts})


def test_the_disk_check_counts_only_what_is_still_to_write() -> None:
    # Only the image to copy is counted (twice, P6): the other one is pulled.
    assert disk(500 * GIB)["disk.enough"]["params"]["need"] == 112 * GIB
    assert disk(500 * GIB, choices={})["disk.enough"]["params"]["need"] == 118 * GIB  # both
    written = {("volume", "v"): 90 * GIB, ("bind", "/srv/b"): 7 * GIB}
    # What the pre-copy wrote is there already; a folder that shrank asks for nothing.
    assert disk(500 * GIB, written=written)["disk.enough"]["params"]["need"] == 20 * GIB
    assert "disk.enough" in disk(24 * GIB, written=written)
    assert "disk.short" in disk(22 * GIB, written=written)
    # Emptied or removed since: all of it is to be written again.
    for state in ("volume_empty", "free"):
        found = disk(500 * GIB, written=written, volume=state, folder="empty")
        assert found["disk.enough"]["params"]["need"] == 112 * GIB, state


def test_the_ledger_notes_what_was_written() -> None:
    now = utcnow()
    ledger = mp.ledger_add(None, "volume", "v", created=True, filled=False, at=now)
    assert mp.written_bytes(ledger) == {}
    ledger = mp.ledger_add(ledger, "volume", "v", created=False, filled=True, at=now, bytes=50)
    assert mp.written_bytes(ledger) == {("volume", "v"): 50}
    # Written, but nobody knows how much: nothing is taken off the need.
    ledger = mp.ledger_add(ledger, "bind", "/b", created=False, filled=True, at=now)
    assert mp.written_bytes(ledger) == {("volume", "v"): 50}


# --- the images of the page after they were copied (F38) ----------------------------------------


def test_an_image_the_migration_loaded_is_not_another_image() -> None:
    source = {"images": [{"reference": APP, "image_id": ID_1, "matches_containers": True}]}

    def outcome(own: dict[str, Any] | None = None, registry: bool = False, **state: Any) -> str:
        facts = {"images": [{"reference": APP, "availability": "not_pullable", **state}]}
        found = ck.image_outcomes(source, facts, own, from_registry=registry)
        copied = ck.images_to_copy(source, facts, own, from_registry=registry)
        assert (APP in copied) == (found[APP] in ("copy", "tag_moved", "tag_exists"))
        return found[APP]

    own = {APP: {"image_id": ID_2, "source_image_id": ID_1}}
    assert outcome(present=True, present_image_id=ID_3) == "tag_exists"
    # The old node's image itself, or the one this migration loaded from it (another id in
    # another image store): nothing to copy, nothing to accept, whoever uses it.
    assert outcome(present=True, present_image_id=ID_1) == "present"
    assert outcome(own, present=True, present_image_id=ID_2) == "present"
    assert outcome(own, present=True, present_image_id=ID_2, used_by=["x-1"]) == "present"
    # The tag was moved on the new node since, or removed there.
    assert outcome(own, present=True, present_image_id=ID_3) == "tag_exists"
    assert outcome(own) == "copy"
    # The stack runs a newer build than the one that was loaded.
    old = {APP: {"image_id": ID_2, "source_image_id": ID_3}}
    assert outcome(old, present=True, present_image_id=ID_2) == "tag_exists"
    # Copied because its tag moved in the registry: not asked again either.
    source["images"][0]["repo_digests"] = [f"x@{ID_1}"]
    moved = {"availability": "pullable", "registry_digest": ID_3}
    assert outcome(**moved) == "copy"
    assert outcome(registry=True, **moved) == "tag_moved"
    assert outcome(own, present=True, present_image_id=ID_2, **moved) == "present"


# --- items a copy does not hold (F35) -----------------------------------------------------------


def test_missing_items_show_their_size_and_stay_accepted() -> None:
    facts = {
        "copy": {"outcome": "recent"},
        "not_in_copy": ["/srv/media"],
        "items": [{"kind": "bind", "source": "/srv/media", "size": 500 * GIB}],
    }
    before = ck.build(facts)
    row = rows(facts)["copy_source.items_not_in_copy"]
    assert row["params"]["items"] == [{"name": "/srv/media", "size": 500 * GIB}]
    facts["items"][0]["size"] += 4096  # type: ignore[index]
    after, accepted = ck.merge(before, ck.build(facts), [ck.row_id(row)])
    assert accepted == [ck.row_id(row)], "a size measured again is not another warning"
    assert not any(r["changed"] for r in after)
    facts["not_in_copy"] = ["/srv/media", "/srv/more"]
    assert ck.merge(before, ck.build(facts), [ck.row_id(row)])[1] == []


def set_stack(env: Env, *, database: bool, manifest_items: list[dict[str, Any]]) -> None:
    async def go() -> None:
        async with runtime_of(env.client).session_factory() as db:
            await db.execute(
                update(Stack).where(Stack.key == KEY).values(has_database_override=database)
            )
            await db.execute(
                update(BackupCopy).values(
                    manifest={"items": manifest_items}, snapshot_time=utcnow() - timedelta(hours=1)
                )
            )
            await db.commit()

    call(env.client, go)


def test_items_left_out_of_the_backups_are_copied_before_the_stop(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        set_stack(env, database=False, manifest_items=[{"kind": "volume", "name": VOLUME}])
        mid = first(env, n)
        found = rows_of(env, mid)
        assert "copy_source.hot" in found and "copy_source.items_not_in_copy" not in found
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]
        [copy] = n.a.of_type("migration.copy")
        assert copy.migration_copy.mode == pb.MIGRATION_COPY_MODE_HOT
        [data] = n.b.of_type("restore.data")
        assert {i.source for i in data.restore_data.items} == {DATA, VOLUME}


@pytest.mark.parametrize("earlier", [True, False])
def test_the_final_copy_never_starts_from_the_hot_one(env: Env, earlier: bool) -> None:
    """A write through a memory map may leave a file's dates as they were: with the hot copy as
    parent restic would keep the content it read while the stack ran. The parent is the last
    copy made with the stack stopped, or none (the node then reads everything)."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        set_stack(env, database=False, manifest_items=[{"kind": "volume", "name": VOLUME}])
        [last] = env.rows(select(BackupCopy.data_snapshot_id))
        if not earlier:

            async def forgotten() -> None:
                async with runtime_of(env.client).session_factory() as db:
                    await db.execute(delete(BackupCopy))
                    await db.commit()

            call(env.client, forgotten)
        mid = first(env, n)
        accept_all(env, mid)
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]
        assert env.get(mid)["precopy"]["hot"] is True
        accept_all(env, mid)
        r = env.client.post(f"{URL}/{mid}/switch", json={"name": "example"}, headers=env.up())
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: ended(env, mid), 40)
        copies = [op.migration_copy for op in n.a.of_type("migration.copy")]
        assert [c.mode for c in copies] == [
            pb.MIGRATION_COPY_MODE_HOT,
            pb.MIGRATION_COPY_MODE_FINAL,
        ]
        parent = last if earlier else ""
        # The hot copy reads everything anyway: the parent is what it compares its files with.
        assert [c.backup.parent_snapshot_id for c in copies] == [parent, parent]
        assert [c.backup.full_check for c in copies] == [False, False]
        assert env.get(mid)["final_full_check"] == (None if earlier else "first_copy")


@pytest.mark.parametrize(
    ("option", "found", "reason"),
    [
        (True, "", "option"),
        (False, "hidden_change", "hidden_change"),
        (False, "check_failed", "check_failed"),
    ],
)
def test_the_final_copy_reads_everything_like_a_backup(
    env: Env, option: bool, found: str, reason: str
) -> None:
    """The rules of every backup (owner, 23 Dec): the stack's option, a file the hot copy found
    changed without a sign, a comparison that failed. The page says it before the switch."""

    def answer(op: pb.Operation) -> pb.OperationResult:
        out = copy_answer(op)
        if op.migration_copy.mode == pb.MIGRATION_COPY_MODE_HOT:
            out.migration_copy.copy.full_check_reason = found
        return out

    with ExitStack() as stack:
        n = Nodes(env, stack, a={"migration.copy": answer})
        set_stack(env, database=False, manifest_items=[{"kind": "volume", "name": VOLUME}])

        async def set_option() -> None:
            async with runtime_of(env.client).session_factory() as db:
                await db.execute(update(Stack).where(Stack.key == KEY).values(full_check=option))
                await db.commit()

        call(env.client, set_option)
        mid = first(env, n)
        accept_all(env, mid)
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]
        assert env.get(mid)["final_full_check"] == reason
        accept_all(env, mid)
        r = env.client.post(f"{URL}/{mid}/switch", json={"name": "example"}, headers=env.up())
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: ended(env, mid), 40)
        final = n.a.of_type("migration.copy")[-1].migration_copy
        assert final.mode == pb.MIGRATION_COPY_MODE_FINAL
        assert (final.backup.full_check, final.backup.parent_snapshot_id) == (True, "")


# --- what an image.export may claim (F25) -------------------------------------------------------


def test_only_the_requested_images_of_an_export_count() -> None:
    def image(reference: str, snapshot: str) -> dict[str, Any]:
        return {"reference": reference, "snapshot_id": snapshot * 64, "failure": "none"}

    op: Any = SimpleNamespace(
        params={"references": [APP]},
        result={"images": [image("tool:1", "a"), image(APP, "b"), image(APP, "c")]},
    )
    assert [i["snapshot_id"] for i in mc.exported_images(op)] == ["b" * 64]


@pytest.mark.parametrize("lie", ["reference", "snapshot", "tags"])
def test_a_lying_export_loads_nothing_on_the_new_node(env: Env, lie: str) -> None:
    def export(op: pb.Operation) -> pb.OperationResult:
        answer = export_answer(op)
        images = answer.image_export.images
        if lie == "reference":
            images.add().CopyFrom(images[0])
            images[-1].reference, images[-1].snapshot_id = "postgres:17", snap("invented")
        elif lie == "snapshot":
            images[0].snapshot_id = META  # the metadata of the good copy
        else:
            runtime_of(env.client).backup_storage.restic_.honest_node = False
        return answer

    def check(op: pb.Operation) -> pb.OperationResult:
        return arrival_check(op, pullable=False)

    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_IMAGE_EXPORT: export}, b={mm.TYPE_CHECK: check})
        state = precopy(env, n, first(env, n))
        copies = env.rows(select(BackupCopy).where(BackupCopy.kind == "image"))
        loads = [i for op in n.b.of_type("image.import") for i in op.image_import.images]
        sent = [r for i in loads for r in i.references]
        if lie == "reference":
            assert state == "precopied" and sorted(sent) == sorted(REFS)
            assert len(copies) == len(REFS)
            return
        body = env.get(str(the_row(env).id))
        assert (state, body["failure_reason"]) == ("failed", "image_failed")
        assert sent == []
        assert META not in {cp.data_snapshot_id for cp in copies}
        alerts = runtime_of(env.client).backup_alerts.events
        assert [e for e in alerts if e[0] == "unknown_copy"], alerts


# --- after a pre-copy, all together (F31, F38) --------------------------------------------------


def test_the_checks_after_a_precopy_know_what_it_did(env: Env) -> None:
    """100 GiB on a node with 150 GiB free, and two images only the old node has."""
    size = 100 * GIB
    arrival = Arrival()
    loaded: dict[str, str] = {}

    def source(op: pb.Operation) -> pb.OperationResult:
        answer = source_check(op)
        for i in answer.migration_source_check.items:
            i.bytes = size if i.name == VOLUME else 1000
        return answer

    def data(op: pb.Operation) -> pb.OperationResult | None:
        answer = arrival.data(op)
        assert answer is not None
        for i in answer.restore_data.items:
            i.total_bytes = size if i.source == VOLUME else 1000
        return answer

    def check(op: pb.Operation) -> pb.OperationResult:
        answer = arrival.check(op)
        r = answer.migration_check
        r.filesystems[0].free_bytes = 150 * GIB - (size if VOLUME in arrival.full else 0)
        for i in r.images:
            i.availability = pb.MIGRATION_IMAGE_AVAILABILITY_NOT_PULLABLE
            i.present, i.present_image_id = i.reference in loaded, loaded.get(i.reference, "")
        return answer

    def load(op: pb.Operation) -> pb.OperationResult:
        answer = ok(op, image_import=pb.ImageImportResult(failure=pb.MIGRATION_FAILURE_NONE))
        for i in op.image_import.images:
            loaded[i.references[0]] = "sha256:" + snap("on the new node" + i.references[0])
            answer.image_import.images.add(
                snapshot_id=i.snapshot_id,
                references=list(i.references),
                image_id=loaded[i.references[0]],
                loaded=True,
                failure=pb.MIGRATION_FAILURE_NONE,
            )
        return answer

    answers = {
        **arrival.answers,
        "restore.data": data,
        mm.TYPE_CHECK: check,
        mm.TYPE_IMAGE_IMPORT: load,
    }
    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_SOURCE_CHECK: source}, b=answers)
        mid = first(env, n)
        assert "disk.enough" in rows_of(env, mid) and "images.copy" in rows_of(env, mid)
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]
        assert set(loaded) == set(REFS)
        assert isinstance(env.get(mid)["precopy"]["data_ms"], int)  # the page's estimate (F42)
        found = rows_of(env, mid)
        assert "disk.short" not in found, found["disk.short"]
        assert "disk.unknown" not in found, "every size was read"
        assert "images.tag_exists" not in found and "images.copy" not in found
        assert sorted(found["images.present"]["params"]["items"]) == sorted(REFS)


# --- the settings of the networks (F23) ---------------------------------------------------------

LABEL = "test-only-network-label-7c1f"
OPTION = "test-only-driver-option-93ad"


def with_network(op: pb.Operation) -> pb.OperationResult:
    answer = source_check(op)
    answer.migration_source_check.networks.add(
        spec=pb.RestoreNetworkCreateParams(
            name="proxy-example",
            driver="bridge",
            labels={"proxy.auth.example": LABEL},
            options={"example.token": OPTION},
        ),
        external=True,
        containers=["example-app-1"],
    )
    return answer


def in_clear(blob: str) -> bool:
    """A canary in ``blob``, also inside a value that is base64 (once more, too)."""

    def strings(value: Any) -> Any:
        if isinstance(value, dict):
            for v in value.values():
                yield from strings(v)
        elif isinstance(value, list):
            for v in value:
                yield from strings(v)
        elif isinstance(value, str):
            yield value

    if LABEL in blob or OPTION in blob:
        return True
    for s in strings(json.loads(blob)):
        try:
            raw = base64.b64decode(s, validate=True)
        except ValueError:
            continue
        if LABEL.encode() in raw or OPTION.encode() in raw:
            return True
    return False


def test_network_labels_and_options_are_never_stored_in_clear(env: Env) -> None:
    def check(op: pb.Operation) -> pb.OperationResult:
        answer = arrival_check(op)
        for net in op.migration_check.networks:
            answer.migration_check.networks.add(
                name=net.spec.name, status=pb.MIGRATION_NETWORK_STATUS_ABSENT
            )
        return answer

    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_SOURCE_CHECK: with_network}, b={mm.TYPE_CHECK: check})
        mid = first(env, n)
        # The new node still gets every setting, to compare it and to create the network.
        [net] = n.b.of_type(mm.TYPE_CHECK)[0].migration_check.networks
        assert dict(net.spec.labels) == {"proxy.auth.example": LABEL}
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]
        [create] = n.b.of_type("restore.network.create")
        assert dict(create.restore_network_create.labels) == {"proxy.auth.example": LABEL}
        assert dict(create.restore_network_create.options) == {"example.token": OPTION}

        [op_id, *_] = env.rows(select(Operation.id).where(Operation.type == mm.TYPE_SOURCE_CHECK))
        r = env.client.get(f"/api/v1/operations/{op_id}")
        assert r.status_code == 200 and "proxy-example" in r.text
        assert not in_clear(r.text)
        for table, column in (("operations", "result"), ("stack_migrations", "preflight")):
            for value in env.rows(text(f"SELECT {column} FROM {table}")):  # noqa: S608
                if value is not None:
                    assert not in_clear(value if isinstance(value, str) else json.dumps(value))
        sealed = the_row(env).network_specs
        assert sealed and LABEL.encode() not in sealed and OPTION.encode() not in sealed


# --- the parent of a macvlan network (F19) ------------------------------------------------------


def test_the_network_gets_the_parent_the_new_node_answered(env: Env) -> None:
    """The choice names a VLAN interface: its number is not added a second time."""

    def source(op: pb.Operation) -> pb.OperationResult:
        answer = source_check(op)
        answer.migration_source_check.networks.add(
            spec=pb.RestoreNetworkCreateParams(
                name="lan-example", driver="macvlan", options={"parent": "eth0.50"}
            ),
            external=True,
            containers=["example-app-1"],
        )
        return answer

    def check(op: pb.Operation) -> pb.OperationResult:
        answer = arrival_check(op)
        answer.migration_check.interfaces.extend(["enp3s0", "enp3s0.50"])
        for net in op.migration_check.networks:
            chosen = net.parent_override
            answer.migration_check.networks.add(
                name=net.spec.name,
                status=pb.MIGRATION_NETWORK_STATUS_ABSENT,
                parent_status=pb.MIGRATION_PARENT_STATUS_PRESENT
                if chosen
                else pb.MIGRATION_PARENT_STATUS_MISSING,
                parent=chosen or "eth0.50",
            )
        return answer

    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_SOURCE_CHECK: source}, b={mm.TYPE_CHECK: check})
        mid = first(env, n)
        assert rows_of(env, mid)["macvlan.parent_missing"]["level"] == "red"
        choice = {"choices": {"macvlan_parents": {"lan-example": "enp3s0.50"}}}
        assert env.client.patch(f"/api/v1/migrations/{mid}", json=choice).status_code == 200
        pump(n.agents, lambda: env.state(mid) == "ready", 30)
        accept_all(env, mid)
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]
        [create] = n.b.of_type("restore.network.create")
        assert dict(create.restore_network_create.options) == {"parent": "enp3s0.50"}


# --- a run-once container at the confirmation (F12, F33) ----------------------------------------


def with_run_once(policy: str = "no", state: str = "exited") -> pb.Inventory:
    inv = fx.default_inventory(inventory_id=f"inv-b-run-once-{policy}-{state}")
    ct = inv.stacks[0].containers.add()
    ct.CopyFrom(inv.stacks[0].containers[0])
    ct.name, ct.id, ct.state, ct.restart_policy = "example-migrate-1", "d" * 64, state, policy
    ct.compose.service = "migrate"
    return inv


def confirm(env: Env, n: Nodes, mid: str) -> Any:
    env.c.advance(seconds=31)
    return post_pumping(env, n.agents, f"{URL}/{mid}/confirm", {"name": "example"})


def test_a_finished_run_once_container_does_not_block_the_confirmation(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n)
        # The node says that it did not end well (an exit code the inventory does not have).
        n.b.inventory = with_run_once()
        n.b.answers["stack.start"] = _not_healthy_check
        r = confirm(env, n, mid)
        assert r.status_code == 409 and r.json()["code"] == "arrival_not_running", r.text
        assert the_row(env).confirmed_at is None
        asked = len(n.b.of_type("stack.start"))
        assert asked == 1
        # Not a run-once container, or nothing at all runs: no need to ask.
        nothing = fx.default_inventory(inventory_id="inv-b-nothing")
        for ct in nothing.stacks[0].containers:
            ct.state, ct.restart_policy = "exited", "no"
        for inventory in (with_run_once("always"), with_run_once(state="dead"), nothing):
            n.b.inventory = inventory
            r = confirm(env, n, mid)
            assert r.status_code == 409 and r.json()["code"] == "arrival_not_running", r.text
        assert len(n.b.of_type("stack.start")) == asked
        # The node's own rule: it exited with code 0 and nothing starts it again.
        n.b.inventory = with_run_once()
        n.b.answers["stack.start"] = default_answer
        r = confirm(env, n, mid)
        assert r.status_code == 202, r.text
        check = n.b.of_type("stack.start")[-1].stack_start
        assert (check.mode, check.stack_key) == (pb.STACK_START_MODE_CHECK, KEY)
        pump(n.agents, lambda: ended(env, mid), 40)
        assert env.get(mid)["state"] == "closed"


# --- what stays on the old node (F41), the removal's time ---------------------------------------


def test_what_stays_on_the_old_node_is_listed(env: Env) -> None:
    def remove(op: pb.Operation) -> pb.OperationResult:
        return ok(
            op,
            stack_remove=pb.StackRemoveResult(
                failure=pb.MIGRATION_FAILURE_NONE,
                objects=[
                    pb.RemovedObject(
                        kind="container", name="example-app-1", state=pb.REMOVED_STATE_REMOVED
                    ),
                    pb.RemovedObject(
                        kind="volume",
                        name=VOLUME,
                        state=pb.REMOVED_STATE_KEPT,
                        reason="in_use_outside",
                    ),
                ],
            ),
        )

    source = {
        "images": [{"reference": r} for r in REFS],
        "networks": [
            {"spec": {"name": "proxy-example", "driver": "bridge"}, "external": True},
            {"spec": {"name": "example_default", "driver": "bridge"}, "external": False},
        ],
    }
    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_STACK_REMOVE: remove})
        mid = seed(env, n, preflight={"facts": {"source": source}, "checks": []})
        assert confirm(env, n, mid).status_code == 202
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert body["state"] == "closed"
        kept = {(k["kind"], k["name"], k["reason"]) for k in body["left"]["kept"]}
        assert kept >= {
            ("volume", VOLUME, "in_use_outside"),
            ("network", "proxy-example", "external_network"),
            *(("image", r, "image") for r in REFS),
        }
        assert {k[1] for k in kept if k[0] == "bind"} == {"/srv/example/config"}
        assert not any(k[1] in ("example_default", "example-app-1") for k in kept)
        folders = [k for k in kept if k[0] == "compose_folder"]
        assert folders == [("compose_folder", WORKDIR, "compose_folder")]
        # As long as the agent may take for a removal (its ``maxRemove``).
        [op] = n.a.of_type(mm.TYPE_STACK_REMOVE)
        assert op.stack_remove.timeout_s == 30 * 60


def test_a_removal_docker_refused_leaves_the_cleanup_open(env: Env) -> None:
    """F17: the old volume is still there, so the migration does not close."""

    def refused(op: pb.Operation) -> pb.OperationResult:
        kept = pb.RemovedObject(
            kind="volume", name=VOLUME, state=pb.REMOVED_STATE_KEPT, reason="remove_failed"
        )
        return pb.OperationResult(
            operation_id=op.operation_id,
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_remove=pb.StackRemoveResult(failure=pb.MIGRATION_FAILURE_DOCKER, objects=[kept]),
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, a={mm.TYPE_STACK_REMOVE: refused})
        mid = seed(env, n)
        assert confirm(env, n, mid).status_code == 202
        pump(n.agents, lambda: env.get(mid)["failure_reason"] is not None, 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("cleaning", "remove_failed")
        assert body["can"]["retry_cleanup"]


# --- an undo that is blocked (F40), the stop time of a second switch (F43) ----------------------


@pytest.mark.parametrize("cause", ["portainer_deploying", "arrival_stop"])
def test_a_blocked_undo_says_why(env: Env, monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    def failing_stop(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_DOCKER),
        )

    migrations = runtime_of(env.client).migrations
    assert migrations is not None

    async def unknown(*_a: Any, **_k: Any) -> str:
        return "unknown"

    monkeypatch.setattr(migrations, "_arrival_settled", unknown)
    portainer = cause == "portainer_deploying"
    with ExitStack() as stack:
        n = Nodes(env, stack, b={"stack.stop": failing_stop})
        mid = seed_running(
            env,
            n,
            "health",
            recreate_route="portainer" if portainer else "agent_compose",
            portainer_create_sent_at=utcnow() if portainer else None,
            bag={
                "rollback": {"phase": "arrival_stop", "reason": "not_healthy", "step": "health"},
                "arrival_touched": True,
            },
        )
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert body["state"] == "rollback_failed"
        wanted = "portainer_deploy_unknown" if portainer else "rollback_blocked"
        assert body["failure_reason"] == wanted
        assert body["blocked_by"] == ("portainer_deploying" if portainer else "arrival_stop_failed")
        assert ("not_restarted", wanted) in env.alerts.events
        assert not n.a.of_type("stack.start"), "the old stack is not started"


def test_a_repeated_stop_settles_only_what_ran_on_the_new_node() -> None:
    def why(reason: str, blocked_by: str | None = None, **bag: Any) -> str | None:
        row: Any = SimpleNamespace(
            state="rollback_failed", failure_reason=reason, result={"blocked_by": blocked_by, **bag}
        )
        return MigrationService._blocked_by(row)

    stopped = {"arrival_stopped": "op"}
    for ran in ("arrival_running", "arrival_stop_failed"):
        assert why("rollback_blocked", ran) == ran
        assert why("rollback_blocked", ran, **stopped) is None
    assert why("rollback_blocked", "portainer_stack_left", **stopped) == "portainer_stack_left"
    assert why("portainer_deploy_unknown", **stopped) == "portainer_deploying"
    assert why("origin_stop_unknown", **stopped) == "origin_stop_unknown"
    assert why("origin_stop_failed", **stopped) == "origin_stop_failed"


def test_a_second_switch_forgets_the_first_stop(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(
            env,
            n,
            "rolled_back",
            stop_operation_id=None,
            recreated_key=None,
            final_copy_id=None,
            preflight={"facts": {}, "checks": []},
            preflight_at=utcnow(),
            downtime_ms=630_000,
        )
        assert env.get(mid)["stopped_at"] is not None
        r = env.client.post(f"{URL}/{mid}/switch", json={"name": "example"}, headers=env.up())
        assert r.status_code == 202, r.text
        body = env.get(mid)  # no node was asked anything yet: the stack runs on the old one
        assert (body["stopped_at"], body["downtime_ms"]) == (None, None)
        change(env, mid, state="rolled_back")
