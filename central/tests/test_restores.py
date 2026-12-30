"""Restore orchestration (stage 10, central side) with fake agents over the channel: plans
and checks, the three modes, the safety copy, the rollback gates, the identity switch and
the claims, step-up and typed name, grants, backups during a restore, central restart, and
the leak rules. Every value is invented."""

import asyncio
import logging
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Operation, Stack
from ferryway_central.db.models_destinations import DataGrant
from ferryway_central.db.models_operations import BackupCopy, ResourceLock
from ferryway_central.db.models_restore import Restore, StackKeyClaim, StackNodeHistory
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restores.alerting import StackRef
from tests import inventory_fixtures as fx
from tests import secrets_fixtures as sx
from tests.agents import EnrolledNode, add_node, agent_client, send, wait_until
from tests.fake_portainer import CreatingPortainer
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    session_of,
    step_up,
)
from tests.restore_fixtures import FakeAgent, add_copy, default_answer, ok, pump
from tests.stage4 import answer_reads
from tests.stage6 import (
    READS,
    REPO_ID,
    FakeStorage,
    RecordingAlerts,
    agent_session,
    call,
    runtime_of,
)


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


class RecordingRestoreAlerts:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.data_failed: list[tuple[list[str], str]] = []
        self.data_complete: list[tuple[list[str] | None, bool]] = []

    async def stack_not_restarted(self, ref: StackRef, containers: list[str], reason: str) -> None:
        self.events.append(("not_restarted", reason))

    async def stack_restarted(self, ref: StackRef) -> None:
        self.events.append(("restarted", str(ref.node_id)))

    async def operation_unknown(self, ref: StackRef, since: datetime) -> None:
        self.events.append(("unknown", str(ref.operation_id)))

    async def stack_running_on_left_node(self, ref: StackRef, *, stopped: bool = True) -> None:
        self.events.append(("running_left" if stopped else "running_left_held", str(ref.node_id)))

    async def stack_running_on_two_nodes(self, ref: StackRef) -> None:
        self.events.append(("two_nodes", str(ref.node_id)))

    async def stack_stopped_on_left_node(self, ref: StackRef) -> None:
        self.events.append(("left_stopped", str(ref.node_id)))

    async def restore_data_failed(self, ref: StackRef, targets: list[str], *, state: str) -> None:
        self.events.append(("data_failed", str(ref.node_id)))
        self.data_failed.append((targets, state))

    async def restore_data_complete(
        self, ref: StackRef, restored: list[str] | None, *, every_item: bool
    ) -> None:
        self.events.append(("data_complete", str(ref.stack_id)))
        self.data_complete.append((restored, every_item))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]


class Env:
    def __init__(self, client: TestClient, agent: TestClient, admin: Admin, c: Clock) -> None:
        self.client, self.agent, self.admin, self.c = client, agent, admin, c
        self.alerts = RecordingRestoreAlerts()
        self.stacks: dict[str, dict[str, Any]] = {}

    def rows(self, statement: Any) -> list[Any]:
        with session_of(self.client) as db:
            return db(statement)

    def restore(self, rid: str) -> dict[str, Any]:
        r = self.client.get(f"/api/v1/restores/{rid}")
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    def stack_id(self, key: str = "compose:example") -> str:
        return str(self.stacks[key]["id"])


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    caplog.set_level(logging.INFO)
    settings = Settings(
        data_dir=tmp_path / "data", database_url=database_url, metadata_dir=tmp_path / "ferryway"
    )
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        runtime = runtime_of(client)
        runtime.backup_storage = FakeStorage(runtime=runtime)
        runtime.backup_alerts = RecordingAlerts()
        with agent_client(client) as agent:
            e = Env(client, agent, admin, c)
            runtime.restore_alerts = e.alerts
            yield e
            # Let the restore steps still running end before the application stops.
            assert runtime.restores is not None
            call(client, runtime.restores.close)


def setup_node(
    env: Env, ws: Any, inventory: pb.Inventory | None = None, reads: bool = True
) -> None:
    send(ws, pb.Frame(inventory=inventory or fx.default_inventory()))
    if reads:
        answer_reads(ws, READS)

    def ready() -> bool:
        r = env.client.get("/api/v1/stacks")
        env.stacks = {s["key"]: s for s in r.json()}
        return len(env.stacks) >= 2 and all(s["definition_read_at"] for s in env.stacks.values())

    wait_until(ready)


def plan(env: Env, agents: list[FakeAgent], **body: Any) -> str:
    r = env.client.post("/api/v1/restores", json=body)
    assert r.status_code == 201, r.text
    rid = str(r.json()["restore_id"])
    pump(agents, lambda: env.restore(rid)["state"] == "ready")
    return rid


def levels(body: dict[str, Any]) -> dict[str, str]:
    return {c["id"]: c["level"] for c in body["checks"]}


def run_to_end(
    env: Env, agents: list[FakeAgent], rid: str, timeout: float = 30.0
) -> dict[str, Any]:
    pump(
        agents,
        lambda: env.restore(rid)["run_state"] in ("succeeded", "failed", "cancelled", "skipped"),
        timeout,
    )
    return env.restore(rid)


# --- mode 2 ------------------------------------------------------------------------------------


def test_new_volumes_end_to_end(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(
            env,
            [a],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="new_volumes",
            target_node_id=node.node_id,
        )
        body = env.restore(rid)
        items = {i["source"]: i for i in body["items"]}
        assert items["example_pgdata"]["target"].startswith("example_pgdata-restore-")
        assert items["/srv/example/app/data"]["kind"] == "bind_to_volume"
        assert items["/srv/example/app/data"]["target"].startswith(
            "example-srv_example_app_data-restore-"
        )
        lv = levels(body)
        assert lv["new_names"] == "green" and lv["targets"] == "green", body["checks"]
        # The data check ran with a read grant and the repository password in the frame only.
        check = a.of_type("restore.data.check")[0]
        assert check.restore_data_check.repository.password
        assert {i.kind for i in check.restore_data_check.items} == {
            pb.RESTORE_ITEM_KIND_VOLUME,
            pb.RESTORE_ITEM_KIND_BIND_TO_VOLUME,
        }
        # Mode 2 needs no typed name and no step-up.
        r = env.client.post(f"/api/v1/restores/{rid}/start", json={})
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "succeeded", body
        creates = a.of_type("restore.volume.create")
        assert len(creates) == 2
        for op in creates:
            labels = dict(op.restore_volume_create.labels)
            assert labels["io.ferryway.restored-from"] == str(copy_id)
            assert "com.docker.compose.project" not in labels
        data = a.of_type("restore.data")[0].restore_data
        assert data.stack_key == "" and not data.overwrite_nonempty
        # The stack was never stopped.
        assert not a.of_type("stack.stop")
        grants = env.rows(select(DataGrant))
        modes = {g.mode for g in grants}
        assert modes == {"read"}, modes
        # expires_at = delivery deadline + the child's timeout + 10 min (design point 4).
        from ferryway_central.restores import children as rchildren
        from ferryway_central.restores import model as rmodel

        for g in grants:
            op = env.rows(select(Operation).where(Operation.id == g.operation_id))[0]
            assert op.sent_at is not None
            want = op.sent_at + rmodel.DELIVERY + rchildren.child_timeout(op) + rmodel.GRANT_MARGIN
            assert g.expires_at == want, (op.type, g.expires_at, want)
        assert not env.rows(select(ResourceLock))


# --- mode 1 ------------------------------------------------------------------------------------


def test_in_place_with_safety_copy(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        body = env.restore(rid)
        lv = levels(body)
        assert lv["safety_copy"] == "green" and lv["targets"] == "green", body["checks"]
        # Typed name and step-up are required; a refusal spends nothing.
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "wrong"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 422 and r.json()["code"] == "name_mismatch", r.text
        r = env.client.post(f"/api/v1/restores/{rid}/start", json={"name": "example"})
        assert r.status_code == 403, r.text
        # The same code again (same time step): the refused start spent nothing.
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "succeeded", body
        # Order: safety copy (backup), stop (in place, policy no), write, start (held).
        kinds = [
            o.type
            for o in a.ops
            if o.type in ("backup", "stack.stop", "restore.data", "stack.start")
        ]
        assert kinds == ["backup", "stack.stop", "restore.data", "stack.start"], kinds
        stop = a.of_type("stack.stop")[0].stack_stop
        assert stop.purpose == pb.STACK_HOLD_PURPOSE_RESTORE_IN_PLACE and stop.set_restart_policy_no
        start = a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD
        assert start.hold_operation_id == a.of_type("stack.stop")[0].operation_id
        assert {p.container: p.name for p in start.policies} == {
            "example-app-1": "unless-stopped",
            "example-db-1": "always",
        }
        data = a.of_type("restore.data")[0].restore_data
        assert data.stack_key == "compose:example" and data.overwrite_nonempty
        copies = env.rows(select(BackupCopy).where(BackupCopy.kind == "pre_restore"))
        assert len(copies) == 1 and str(copies[0].restore_id) == rid
        assert body["safety_copy_id"] == str(copies[0].id)
        assert body["downtime_ms"] == 30_000
        assert "restarted" in env.alerts.kinds() and "data_complete" in env.alerts.kinds()
        assert "data_failed" not in env.alerts.kinds()
        assert not env.rows(select(ResourceLock))
        actions = [e.action for e in env.rows(select(AuditEntry))]
        assert "restore.start" in actions and "restore.end" in actions


def test_in_place_of_a_kept_copy_takes_its_safety_copy_on_the_current_destination(
    env: Env,
) -> None:
    """A copy kept on the stack's older destination after a "keep" destination change (owner
    decision of 11 Dec) is restored in place: the safety copy goes to the stack's current
    repository, which the restore locks with the old one, and the restore runs to the end."""
    from ferryway_central.db.models_operations import LockResource

    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        kept_repo = call(env.client, _other_destination, env, UUID(env.stack_id()))
        copy_id = add_copy(env.client, repo_id=kept_repo)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        seen: set[UUID] = set()

        def ended() -> bool:
            for lk in env.rows(select(ResourceLock)):
                if lk.resource_type == LockResource.REPOSITORY.value:
                    seen.add(lk.resource_id)
            return env.restore(rid)["run_state"] in ("succeeded", "failed", "cancelled")

        pump([a], ended, 30.0)
        body = env.restore(rid)
        assert body["run_state"] == "succeeded", body
        assert {kept_repo, REPO_ID} <= seen, seen
        safety = env.rows(select(BackupCopy).where(BackupCopy.kind == "pre_restore"))
        assert len(safety) == 1 and safety[0].repository_id == REPO_ID
        assert a.of_type("restore.data") and not env.rows(select(ResourceLock))


async def _other_destination(env: Env, stack_id: UUID) -> UUID:
    """A second destination with a ready repository of the stack on it: its id."""
    from ferryway_central.db.models_destinations import (
        Destination,
        DestinationKind,
        Repository,
        RepositoryStatus,
    )
    from ferryway_central.ids import uuid7

    repo_id = uuid7()
    async with runtime_of(env.client).session_factory() as db:
        dest = Destination(
            id=uuid7(),
            name=f"nas-{str(repo_id)[-6:]}",
            kind=DestinationKind.LOCAL.value,
            params={"path": f"/srv/backups-{str(repo_id)[-6:]}"},
        )
        db.add(dest)
        await db.flush()
        db.add(
            Repository(
                id=repo_id,
                stack_id=stack_id,
                destination_id=dest.id,
                path=f"repos/{repo_id}",
                status=RepositoryStatus.READY.value,
            )
        )
        await db.commit()
    return repo_id


def test_safety_copy_fails_at_once_when_the_destination_changed_after_the_start(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stack's destination changed between the start of the restore and its safety copy:
    the parent does not hold the new repository, and nothing would ever free it for the child.
    The safety copy fails at once (``destination_changed``) instead of holding the node until
    its queue deadline, and the restore stops before the stack."""
    from ferryway_central.restores.service import RestoreService

    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        runtime = runtime_of(env.client)
        storage = runtime.backup_storage
        assert isinstance(storage, FakeStorage)
        stack_id = UUID(env.stack_id())
        storage.repos[stack_id] = REPO_ID
        newer = call(env.client, _other_destination, env, stack_id)

        async def seen_at_begin(self: RestoreService, restore_id: UUID) -> UUID:
            storage.repos[stack_id] = newer  # changed right after the restore's locks
            return REPO_ID

        monkeypatch.setattr(RestoreService, "_safety_copy_repository", seen_at_begin)
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid, timeout=20.0)
        assert body["run_state"] == "failed", body
        assert body["failure_reason"] == "safety_copy_failed", body
        safety = env.rows(
            select(Operation).where(Operation.type == "backup", Operation.parent_id.is_not(None))
        )
        assert [(o.status, o.failure_reason) for o in safety] == [("failed", "destination_changed")]
        assert not a.of_type("stack.stop") and not a.of_type("restore.data")
        assert not env.rows(select(ResourceLock))


def _exclude_data(env: Env) -> None:
    stack = env.client.get(f"/api/v1/stacks/{env.stack_id()}").json()
    for comp in stack["components"]:
        if comp["kind"] in ("volume", "bind") and comp["choosable"]:
            r = env.client.patch(
                f"/api/v1/stacks/{env.stack_id()}/components/{comp['id']}",
                json={"included": False},
            )
            assert r.status_code == 200, r.text


def test_in_place_check_red_when_the_safety_copy_would_hold_no_data(env: Env) -> None:
    """Every volume and bind folder of the stack excluded since the copy: the safety copy would
    be a definition-only copy (owner decision of 11 Dec), which could not undo the write. The
    check says so before the start; the user may skip the safety copy on purpose."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        _exclude_data(env)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        body = env.restore(rid)
        safety = next(c for c in body["checks"] if c["id"] == "safety_copy")
        assert (safety["level"], safety["key"]) == (
            "red",
            "restore.checks.safety_copy_impossible",
        )
        yellow = [c["id"] for c in body["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert (r.status_code, r.json()["code"]) == (409, "checks_red"), r.text
        assert not env.rows(select(BackupCopy).where(BackupCopy.kind == "pre_restore"))
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow, "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert not env.rows(select(BackupCopy).where(BackupCopy.kind == "pre_restore"))


def test_in_place_refused_when_the_safety_copy_holds_no_data(env: Env) -> None:
    """The run-time backstop: the volumes and bind folders are excluded after the checks. The
    safety copy is definition-only, so the restore fails before stopping anything (it used to
    fail with nothing_to_copy)."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        assert levels(env.restore(rid))["safety_copy"] == "green"
        _exclude_data(env)
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert (body["run_state"], body["failure_reason"]) == ("failed", "safety_copy_failed")
        assert not a.of_type("backup")  # the central wrote the definition-only copy itself
        assert not a.of_type("stack.stop") and not a.of_type("restore.data")
        safety = env.rows(select(BackupCopy).where(BackupCopy.kind == "pre_restore"))
        assert [c.definition_only for c in safety] == [True]
        assert not env.rows(select(ResourceLock))


def test_in_place_data_failure_restarts_the_stack(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)

        def data_fails(op: pb.Operation) -> pb.OperationResult | None:
            if op.type == "restore.data":
                return _restic_fails(op)
            if op.type == "stack.start":
                return pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    detail="not_healthy",
                    stack_start=pb.StackStartResult(
                        failure=pb.STACK_FAILURE_NOT_HEALTHY,
                        containers=[
                            pb.RestoreContainerState(name="example-db-1", status="restarting")
                        ],
                    ),
                )
            return default_answer(op)

        a = FakeAgent(ws, answers={"restore.data": data_fails, "stack.start": data_fails})
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, (
            r.text,
            [c for c in env.restore(rid)["checks"] if c["level"] != "green"],
        )
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "failed" and body["failure_reason"] == "data_failed", body
        assert body["data_written"] is True
        assert a.of_type("stack.start"), "the stack must be started after a failed write"
        assert not a.of_type("backup")
        assert ("not_restarted", "not_healthy") in env.alerts.events
        assert ("data_failed", node.node_id) in env.alerts.events
        # Started again, but not healthy: neither "runs again" nor "stays stopped".
        assert [state for _, state in env.alerts.data_failed] == ["unhealthy"]
        assert "data_complete" not in env.alerts.kinds()
        actions = [
            (e.action, e.detail)
            for e in env.rows(select(AuditEntry))
            if e.action == "restore.start"
        ]
        assert actions[0][1]["skip_safety_copy"] is True


def _item_results(op: pb.Operation, started: int) -> list[pb.RestoreItemResult]:
    """The agent's per-item result: the first ``started`` items were being written."""
    return [
        pb.RestoreItemResult(
            kind=i.kind, source=i.source, target=i.target, write_started=n < started
        )
        for n, i in enumerate(op.restore_data.items)
    ]


def _first_target(op: pb.Operation) -> str:
    first = op.restore_data.items[0]
    return first.target or first.source


def _restic_fails(op: pb.Operation) -> pb.OperationResult:
    """restic fails while writing the first item (no count reported)."""
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        detail="restic",
        restore_data=pb.RestoreDataResult(
            failure=pb.RESTORE_FAILURE_RESTIC, items=_item_results(op, 1)
        ),
    )


def _sources_fail(op: pb.Operation) -> pb.OperationResult:
    """restic fails while listing the snapshot's sources, before any item is written."""
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        detail="restic",
        restore_data=pb.RestoreDataResult(
            failure=pb.RESTORE_FAILURE_RESTIC, items=_item_results(op, 0)
        ),
    )


def _repository_lost_mid_write(op: pb.Operation) -> pb.OperationResult:
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        detail="repository",
        restore_data=pb.RestoreDataResult(
            failure=pb.RESTORE_FAILURE_REPOSITORY, items=_item_results(op, 1)
        ),
    )


def test_partial_write_alert_records_the_targets(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": _restic_fails})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed" and body["data_written"] is True, body
        # Only the item restic was writing: the others were never touched.
        data = a.of_type("restore.data")[0]
        assert len(data.restore_data.items) > 1
        assert env.alerts.data_failed == [([_first_target(data)], "running")]
        assert ("data_failed", node.node_id) in env.alerts.events


def test_partial_write_from_an_agent_without_write_started(env: Env) -> None:
    """An agent that predates ``write_started``: restic's exit code (set only once restic ran
    for the item) still marks the item."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)

        def old_agent(op: pb.Operation) -> pb.OperationResult:
            result = _restic_fails(op)
            for n, item in enumerate(result.restore_data.items):
                item.write_started = False
                item.restic_exit_code = 1 if n == 0 else 0
            return result

        a = FakeAgent(ws, answers={"restore.data": old_agent})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed", body
        data = a.of_type("restore.data")[0]
        assert env.alerts.data_failed == [([_first_target(data)], "running")]


def test_write_failing_before_any_item_raises_no_partial_alert(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": _sources_fail})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        # Accepted, so possibly written, but the agent reports that no item was begun.
        assert body["failure_reason"] == "data_failed" and body["data_written"] is True, body
        assert a.of_type("stack.start") and "restarted" in env.alerts.kinds()
        assert "data_failed" not in env.alerts.kinds()


def test_check_code_after_the_write_began_is_a_partial_write(env: Env) -> None:
    """A code that refuses a write before it starts (the repository) ends one under way
    too: then it is a failed write, not a refusal."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": _repository_lost_mid_write})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed", body
        data = a.of_type("restore.data")[0]
        assert env.alerts.data_failed == [([_first_target(data)], "running")]


def test_result_without_accepted_frame_counts_as_a_write(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        # The "accepted" frame is lost: the result alone shows the agent ran the write.
        a = FakeAgent(ws, answers={"restore.data": _restic_fails}, unaccepted={"restore.data"})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed" and body["data_written"] is True, body
        data = a.of_type("restore.data")[0]
        assert env.alerts.data_failed == [([_first_target(data)], "running")]


def test_data_child_never_accepted_raises_no_partial_alert(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        # The agent refuses the write: nothing was written, the volumes are untouched.
        a = FakeAgent(ws, reject={"restore.data"})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed", body
        assert body["data_written"] is False
        assert a.of_type("stack.start"), "the failure path starts the stack again"
        assert "restarted" in env.alerts.kinds()
        assert "data_failed" not in env.alerts.kinds()


def test_partial_write_on_a_stack_that_was_not_running(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)

        def nothing_to_stop(op: pb.Operation) -> pb.OperationResult | None:
            return ok(op, stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_NONE, held=False))

        a = FakeAgent(ws, answers={"stack.stop": nothing_to_stop, "restore.data": _restic_fails})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed" and body["data_written"] is True, body
        assert not a.of_type("stack.start"), "a stack that was not running is not started"
        assert [state for _, state in env.alerts.data_failed] == ["stopped"]


def test_a_restore_of_some_items_reports_only_those(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.patch(
            f"/api/v1/restores/{rid}",
            json={
                "items": [{"kind": "bind", "source": "/srv/example/app/data", "selected": False}]
            },
        )
        assert r.status_code == 200, r.text
        pump([a], lambda: env.restore(rid)["state"] == "ready")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "succeeded", body
        [(restored, every_item)] = env.alerts.data_complete
        assert restored is not None and "/srv/example/app/data" not in restored
        assert "example_pgdata" in restored and every_item is False


def test_backup_refused_while_restore_open(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)

        def hold(op: pb.Operation) -> pb.OperationResult | None:
            return None  # the write never answers: the restore stays open

        a = FakeAgent(ws, answers={"restore.data": hold})
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a], lambda: bool(a.of_type("restore.data")))
        r = env.client.post(f"/api/v1/stacks/{env.stack_id()}/backup")
        assert r.status_code == 409 and r.json()["code"] == "restore_in_progress", r.text
        # A second plan's checks wait for the node (the parent holds its lock): no start.
        r = env.client.post(
            "/api/v1/restores",
            json={"stack_id": env.stack_id(), "copy_id": str(copy_id), "mode": "in_place"},
        )
        rid2 = r.json()["restore_id"]
        for _ in range(10):
            a.step(0.05)
        assert env.restore(rid2)["state"] == "checking"
        r = env.client.post(
            f"/api/v1/restores/{rid2}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 409 and r.json()["code"] == "preflight_stale", r.text
        # Locks: node (exclusive) and repository (shared) on the parent; the child has none.
        locks = env.rows(select(ResourceLock))
        parent = env.restore(rid)["operation_id"]
        assert {(str(lk.operation_id), lk.resource_type, lk.mode) for lk in locks} == {
            (parent, "node", "exclusive"),
            (parent, "repository", "shared"),
        }
        # The open restore's copy is kept by the retention (stage 9).
        from ferryway_central.restores.service import open_copies

        runtime = runtime_of(env.client)

        async def protected() -> list[UUID]:
            async with runtime.session_factory() as db:
                return await open_copies(db, REPO_ID)

        assert call(env.client, protected) == [copy_id]
        # The write's read grant outlives a 24 h restore.
        data_op = a.of_type("restore.data")[0].operation_id
        grant = env.rows(select(DataGrant).where(DataGrant.operation_id == UUID(data_op)))[0]
        assert grant.mode == "read"
        assert (grant.expires_at - grant.created_at).total_seconds() > 24 * 3600


# --- mode 3 ------------------------------------------------------------------------------------


def two_nodes(env: Env) -> tuple[EnrolledNode, EnrolledNode]:
    a = add_node(env.client, env.agent, env.c, env.admin, "node-example")
    b = add_node(env.client, env.agent, env.c, env.admin, "node-example-b")
    return a, b


def empty_inventory() -> pb.Inventory:
    return fx.inventory([], inventory_id="inv-empty")


def test_full_stack_switch_and_claims(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)
        a = FakeAgent(wa)

        def recreated(op: pb.Operation) -> pb.OperationResult | None:
            # The recreated stack shows up in node B's inventory before the switch: claimed.
            b.inventory = fx.default_inventory()
            return default_answer(op)

        b = FakeAgent(
            wb, inventory=empty_inventory(), answers={"restore.stack.recreate": recreated}
        )
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        body = env.restore(rid)
        assert body["recreate_route"] in ("agent_compose", "agent_description"), body
        lv = levels(body)
        assert lv["names"] == "green" and lv["origin"] == "green", body["checks"]
        yellow = [c["id"] for c in body["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text

        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (
            body["failure_reason"],
            body["steps"],
            body["children"],
            body["result"],
        )
        stop = a.of_type("stack.stop")[0].stack_stop
        assert stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE and stop.set_restart_policy_no
        assert b.of_type("restore.stack.recreate") and not a.of_type("stack.start")
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == nb.node_id and stack.key == "compose:example"
        history = env.rows(select(StackNodeHistory))
        assert len(history) == 1 and str(history[0].to_node_id) == nb.node_id
        claims = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert [(str(cl.node_id), cl.kind) for cl in claims] == [(na.node_id, "remnant")]
        # Node A's inventory still shows the stack: no second Stack is created there.
        send(wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-after")))
        pump([a, b], lambda: True)
        stacks = env.rows(
            select(Stack).where(Stack.key == "compose:example", Stack.deleted_at.is_(None))
        )
        assert len(stacks) == 1
        # Its containers run there: the remnant is stopped again (point 31) and alerted.
        pump([a, b], lambda: len(a.of_type("stack.stop")) == 2)
        again = a.of_type("stack.stop")[1].stack_stop
        assert again.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE and again.set_restart_policy_no
        assert "running_left" in env.alerts.kinds()
        assert "restore.remnant_stopped" in [e.action for e in env.rows(select(AuditEntry))]
        r = env.client.get(f"/api/v1/stacks/{env.stack_id()}/claims")
        assert r.status_code == 200 and r.json()["claims"][0]["kind"] == "remnant"


def test_definition_only_copy_recreates_the_stack(env: Env) -> None:
    """Owner decision of 11 Dec: a definition-only copy restores the whole stack on another
    node with no data step; the other modes are refused."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client, definition_only=True)
        for mode in ("in_place", "new_volumes"):
            r = env.client.post(
                "/api/v1/restores",
                json={
                    "stack_id": env.stack_id(),
                    "copy_id": str(copy_id),
                    "mode": mode,
                    "target_node_id": na.node_id,
                },
            )
            assert r.status_code == 422 and r.json()["code"] == "definition_only_copy", r.text
        a = FakeAgent(wa)
        b = FakeAgent(wb, inventory=empty_inventory())
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        body = env.restore(rid)
        assert levels(body)["items"] == "green", body["checks"]
        assert "restore.checks.definition_only" in [c["key"] for c in body["checks"]]
        assert "red" not in levels(body).values(), body["checks"]
        yellow = [c["id"] for c in body["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert not a.of_type("restore.data") and not b.of_type("restore.data")
        assert b.of_type("restore.stack.recreate")
        steps = {s["name"]: s["state"] for s in body["steps"]}
        assert steps["data"] == "done" and steps["recreate"] == "done", steps


def test_full_stack_rollback_gate(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)

        def unhealthy(op: pb.Operation) -> pb.OperationResult | None:
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                detail="not_healthy",
                restore_stack_recreate=pb.RestoreStackRecreateResult(
                    failure=pb.RESTORE_FAILURE_NOT_HEALTHY,
                    stack_key="compose:example",
                    containers=[pb.RestoreContainerState(name="example-app-1", status="exited")],
                ),
            )

        arrival_stop: list[pb.Operation] = []

        def stop_never(op: pb.Operation) -> pb.OperationResult | None:
            arrival_stop.append(op)
            return None  # the arrival stop does not answer yet

        a = FakeAgent(wa)
        b = FakeAgent(
            wb,
            inventory=empty_inventory(),
            answers={"restore.stack.recreate": unhealthy, "stack.stop": stop_never},
        )
        b.answers["restore.stack.recreate"] = lambda op: (
            setattr(b, "inventory", fx.default_inventory()) or unhealthy(op)
        )
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: bool(arrival_stop))
        # Gate: while the arrival stop has no outcome, the origin is never started.
        for _ in range(20):
            a.step(0.05)
            b.step(0.05)
        assert not a.of_type("stack.start")
        stop = arrival_stop[0]
        assert (
            stop.stack_stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE
            and stop.stack_stop.set_restart_policy_no
        )
        send(
            wb,
            pb.Frame(
                operation_result=ok(
                    stop,
                    stack_stop=pb.StackStopResult(
                        failure=pb.STACK_FAILURE_NONE, held=True, stopped=["example-app-1"]
                    ),
                )
            ),
        )
        body = run_to_end(env, [a, b], rid)
        assert (
            body["run_state"] == "failed" and body["failure_reason"] == "not_healthy_rolled_back"
        ), body
        start = a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD
        assert start.hold_operation_id == a.of_type("stack.stop")[0].operation_id
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == na.node_id
        claims = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert [(str(cl.node_id), cl.kind) for cl in claims] == [(nb.node_id, "remnant")]


def test_full_stack_rollback_blocked(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)

        def failed(op: pb.Operation) -> pb.OperationResult | None:
            if op.type == "restore.stack.recreate":
                return pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    detail="start",
                    restore_stack_recreate=pb.RestoreStackRecreateResult(
                        failure=pb.RESTORE_FAILURE_START,
                        containers=[pb.RestoreContainerState(name="example-app-1")],
                    ),
                )
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                detail="docker",
                stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_DOCKER),
            )

        a = FakeAgent(wa)
        b = FakeAgent(
            wb,
            inventory=empty_inventory(),
            answers={"restore.stack.recreate": failed, "stack.stop": failed},
        )
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["failure_reason"] == "rollback_blocked", body
        assert not a.of_type("stack.start"), "the origin must stay down"
        assert ("not_restarted", "rollback_blocked") in env.alerts.events


# --- rules ---------------------------------------------------------------------------------


def test_grants_refused_for_non_repository_types(env: Env) -> None:
    from ferryway_central.destinations import grants as data_grants
    from ferryway_central.destinations.errors import DestinationError

    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        add_copy(env.client)
    runtime = runtime_of(env.client)

    async def try_types() -> list[str]:
        from ferryway_central.db.models_destinations import GrantMode, Repository
        from tests.stage6 import REPO_ID

        refused = []
        async with runtime.session_factory() as db:
            repo = await db.get(Repository, REPO_ID)
            assert repo is not None
            for t in (
                "restore",
                "stack.stop",
                "stack.start",
                "restore.volume.create",
                "restore.network.create",
                "restore.restart_policy",
            ):
                op = Operation(
                    type=t,
                    node_id=UUID(node.node_id),
                    stack_id=repo.stack_id,
                    status="sent",
                    requested_by="system",
                    deadline_at=env.c.now,
                )
                db.add(op)
                await db.flush()
                try:
                    await data_grants.create(
                        db, operation=op, repository=repo, mode=GrantMode.READ, now=env.c.now
                    )
                except DestinationError as err:
                    refused.append(err.code)
            await db.rollback()
        return refused

    assert call(env.client, try_types) == ["grant_mismatch"] * 6


def test_central_restart_takes_the_failure_path(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        held: list[pb.Operation] = []

        def wait(op: pb.Operation) -> pb.OperationResult | None:
            held.append(op)
            return None

        a = FakeAgent(ws, answers={"restore.data": wait})
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a], lambda: bool(held))
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        call(env.client, runtime.restores.recover)  # as at a central start
        # The write ends (Resync after the restart): success, yet the restore never moves
        # forward: the stack is started and the outcome is central_restarted.
        send(
            ws,
            pb.Frame(
                resync=pb.Resync(
                    entries=[
                        pb.JournalEntry(
                            operation_id=held[0].operation_id,
                            type="restore.data",
                            state="finished",
                            outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                            restore_result=ok(
                                held[0],
                                restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_NONE),
                            ),
                        )
                    ]
                )
            ),
        )
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "failed" and body["failure_reason"] == "central_restarted", (
            body["failure_reason"],
            body["steps"],
            body["result"],
        )
        assert a.of_type("stack.start")
        assert "data_failed" not in env.alerts.kinds(), "the write itself succeeded"


def _assert_no_leak(env: Env, caplog: pytest.LogCaptureFixture, password: str) -> None:
    rids = [str(r.id) for r in env.rows(select(Restore))]
    texts = [
        *(env.client.get(f"/api/v1/restores/{rid}").text for rid in rids),
        env.client.get("/api/v1/restores").text,
        caplog.text,
        repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
        repr([(r.result, r.preflight, r.items) for r in env.rows(select(Restore))]),
        repr([(o.params, o.result) for o in env.rows(select(Operation))]),
    ]
    for text in texts:
        for secret in (password, sx.INLINE_SECRET, sx.CIFS_SECRET, sx.DOTENV_SECRET):
            assert secret not in text


def test_leak_no_definition_or_secret_in_answers(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(
            env,
            [a],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="new_volumes",
            target_node_id=node.node_id,
        )
        env.client.post(f"/api/v1/restores/{rid}/start", json={})
        run_to_end(env, [a], rid)
        password = a.of_type("restore.data")[0].restore_data.repository.password
    texts = [
        env.client.get(f"/api/v1/restores/{rid}").text,
        env.client.get("/api/v1/restores").text,
        caplog.text,
        repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
        repr([(r.result, r.preflight, r.items) for r in env.rows(select(Restore))]),
        repr([(o.params, o.result) for o in env.rows(select(Operation))]),
    ]
    secrets = [password, sx.INLINE_SECRET, sx.CIFS_SECRET, sx.DOTENV_SECRET]
    for text in texts:
        for secret in secrets:
            assert secret not in text


# --- Portainer route ---------------------------------------------------------------------------


def test_portainer_deploy_wait_is_five_minutes_or_the_health_timeout() -> None:
    from ferryway_central.restores import model as rmodel

    assert rmodel.portainer_deploy_wait(30) == timedelta(minutes=5)
    assert rmodel.portainer_deploy_wait(15 * 60) == timedelta(minutes=15)


def test_portainer_route_rules() -> None:
    from ferryway_central.definitions import bundle as bundles
    from ferryway_central.restores import plan as rplan

    labels = {"Config": {"Labels": {"com.docker.compose.project": "Example"}}}
    docker = {"containers": [labels], "volumes": [], "networks": []}
    portainer = {
        "file": "services: {}\n",
        "env": [{"name": "K", "value": "v"}],
        "additional_files": [],
    }
    ok_, reason, body = rplan.portainer_route(
        {"docker": docker, "portainer": portainer}, "portainer"
    )
    assert ok_ and reason is None and body is not None and body["name"] == "example"
    assert (
        rplan.portainer_route(
            {"docker": docker, "portainer": {**portainer, "additional_files": ["a"]}}, "portainer"
        )[1]
        == "portainer_additional_files"
    )
    assert rplan.portainer_route({"docker": docker}, "container")[1] == "single_container"

    def compose(content: str, configs: int = 1) -> dict[str, Any]:
        files = [
            bundles.file_entry("/srv/x/compose.yaml", "compose", content.encode()),
            bundles.file_entry("/srv/x/.env", "env", b"A=1\n"),
        ]
        return {
            "docker": docker,
            "compose": {
                "working_dir": "/srv/x",
                "config_files": ["/srv/x/compose.yaml"] * configs,
                "missing_files": [],
                "files": files,
            },
        }

    ok_, _reason, body = rplan.portainer_route(
        compose("services:\n  a:\n    image: busybox:1.37\n"), "compose"
    )
    assert ok_ and body is not None and body["env"] == [{"name": "A", "value": "1"}]
    for bad in (
        "    env_file: x.env\n",
        "    build: .\n",
        "    volumes:\n      - ./data:/data\n",
        "    volumes:\n      - type: bind\n        source: ./data\n        target: /data\n",
        "    volumes:\n      - type: bind\n        source: '../data'\n        target: /data\n",
        "    volumes:\n      - ~/data:/data\n",
        "    env_file:\n      - path: ./a.env\n",
        '    volumes: ["./data:/data"]\n',
    ):
        assert (
            rplan.portainer_route(compose("services:\n  a:\n" + bad), "compose")[1]
            == "portainer_not_expressible"
        )
    assert (
        rplan.portainer_route(compose("services: {}\n", configs=2), "compose")[1]
        == "portainer_not_expressible"
    )


@pytest.fixture
def portainer_env(env: Env, monkeypatch: pytest.MonkeyPatch) -> tuple[Env, CreatingPortainer]:
    from ferryway_central.restores import plan as rplan

    fake = CreatingPortainer()
    runtime_of(env.client).portainer.transport = fake.transport  # type: ignore[union-attr]
    body = {
        "name": "portainer-example",
        "url": "https://portainer.example.test:9443",
        "api_key": sx.PORTAINER_KEY,
    }
    r = env.client.post(
        "/api/v1/portainer-instances", json=body, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 201, r.text
    env.c.advance(seconds=31)

    def route(bundle: Any, kind: str) -> tuple[bool, str | None, dict[str, Any] | None]:
        return (
            True,
            None,
            {
                "name": "example",
                "file": "services:\n  app:\n    image: busybox:1.37\n",
                "env": [{"name": "DB_PASSWORD", "value": sx.PORTAINER_ENV_SECRET}],
            },
        )

    monkeypatch.setattr(rplan, "portainer_route", route)
    return env, fake


def _portainer_nodes(env: Env) -> tuple[EnrolledNode, EnrolledNode]:
    return two_nodes(env)


def _session(env: Env, node: EnrolledNode, engine: str) -> Any:
    from contextlib import contextmanager

    from tests.agents import channel, connect
    from tests.stage6 import resync

    @contextmanager
    def go() -> Iterator[Any]:
        with channel(env.agent, node.fingerprint) as ws:
            connect(ws, docker_engine_id=engine)
            resync(ws)
            yield ws

    return go()


def _matched(env: Env, node: EnrolledNode) -> None:
    from tests.helpers import settle

    runtime = runtime_of(env.client)

    def done() -> bool:
        settle(env.client)
        call(env.client, runtime.portainer.sync_all)  # type: ignore[union-attr]
        return bool(
            env.client.get(f"/api/v1/nodes/{node.node_id}").json()["portainer_match"] == "matched"
        )

    wait_until(done, 10)


def test_full_stack_through_portainer(
    portainer_env: tuple[Env, CreatingPortainer], caplog: pytest.LogCaptureFixture
) -> None:
    env, fake = portainer_env
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        body = env.restore(rid)
        assert body["recreate_route"] == "portainer", body
        assert levels(body)["recreate"] == "green", body["checks"]
        yellow = [c["id"] for c in body["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert fake.created == [
            {
                "name": "example",
                "stackFileContent": "services:\n  app:\n    image: busybox:1.37\n",
                "env": [{"name": "DB_PASSWORD", "value": sx.PORTAINER_ENV_SECRET}],
                "endpoint": 2,
            }
        ]
        check = b.of_type("stack.start")[0].stack_start
        assert check.mode == pb.STACK_START_MODE_CHECK and check.stack_key == "compose:example"
        assert not b.of_type("restore.stack.recreate")
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == nb.node_id and stack.portainer_stack_id == 77
    texts = [
        env.client.get(f"/api/v1/restores/{rid}").text,
        caplog.text,
        repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
        repr([(o.params, o.result) for o in env.rows(select(Operation))]),
    ]
    for text in texts:
        assert sx.PORTAINER_ENV_SECRET not in text


def test_the_checks_leave_the_database_free_while_portainer_answers(
    portainer_env: tuple[Env, CreatingPortainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Portainer may take its whole time limit: every other write went on waiting for it."""
    from ferryway_central.portainer.client import PortainerClient

    env, _fake = portainer_env
    na, nb = _portainer_nodes(env)
    runtime = runtime_of(env.client)
    free: list[bool] = []
    stacks_all = PortainerClient.stacks_all

    async def asked(self: PortainerClient) -> Any:
        try:
            async with asyncio.timeout(1), runtime.session_factory.begin() as db:
                await db.execute(select(1))
            free.append(True)
        except TimeoutError:
            free.append(False)
        return await stacks_all(self)

    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        monkeypatch.setattr(PortainerClient, "stacks_all", asked)
        rid = plan(
            env,
            [FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        assert levels(env.restore(rid))["recreate"] == "green"
        assert free and all(free)

        # The checks start again while Portainer answers: that answer is not used.
        gens: list[int] = []

        async def set_state(state: str, more: int) -> None:
            async with runtime.session_factory.begin() as db:
                row = await db.get(Restore, UUID(rid))
                assert row is not None and row.preflight is not None
                gens.append(int(row.preflight["gen"]) + more)
                row.preflight = {**row.preflight, "gen": gens[-1], "started": True}
                row.state = state

        async def overtaken(self: PortainerClient) -> Any:
            if len(gens) == 1:
                await set_state("checking", 1)
            return await stacks_all(self)

        monkeypatch.setattr(PortainerClient, "stacks_all", overtaken)
        call(env.client, lambda: set_state("checking", 0))
        call(env.client, lambda: runtime.restores.evaluate(UUID(rid)))  # type: ignore[union-attr]
        row = env.rows(select(Restore).where(Restore.id == UUID(rid)))[0]
        assert row.state == "ready" and row.preflight["gen"] == gens[0] + 1


def _portainer_restore(
    env: Env, a: FakeAgent, b: FakeAgent, nb: EnrolledNode, copy_id: UUID
) -> str:
    rid = plan(
        env,
        [a, b],
        stack_id=env.stack_id(),
        copy_id=str(copy_id),
        mode="full_stack",
        target_node_id=nb.node_id,
    )
    assert env.restore(rid)["recreate_route"] == "portainer"
    yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
    r = env.client.post(
        f"/api/v1/restores/{rid}/start",
        json={"name": "example", "accept_warnings": yellow},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 202, r.text
    return rid


def test_portainer_route_waits_for_the_deployment(
    portainer_env: tuple[Env, CreatingPortainer],
) -> None:
    """Portainer 2.45 answers the create before ``compose up`` has run (status 3, deploying):
    the health check goes out only once the stack is active (found by the end-to-end test)."""
    env, fake = portainer_env
    fake.deploy_states = [3, 3, 1]
    seen: list[int] = []

    def check(op: pb.Operation) -> pb.OperationResult | None:
        seen.append(fake.status_reads)
        return default_answer(op)

    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a = FakeAgent(wa)
        b = FakeAgent(wb, inventory=empty_inventory(), answers={"stack.start": check})
        rid = _portainer_restore(env, a, b, nb, copy_id)
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert seen == [3], (seen, fake.status_reads)  # sent after the third read: active
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == nb.node_id and stack.portainer_stack_id == 77


def test_portainer_deployment_failure_rolls_back(
    portainer_env: tuple[Env, CreatingPortainer],
) -> None:
    env, fake = portainer_env
    fake.deploy_states = [3, 4]
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = _portainer_restore(env, a, b, nb, copy_id)
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "failed", body["steps"]
        assert body["failure_reason"] == "recreate_failed", body["failure_reason"]
        assert body["result"]["portainer_error"] == "deploy", body["result"]
        steps = {st["name"]: st["state"] for st in body["steps"]}
        assert steps["recreate"] == "failed" and steps["rollback"] == "done", steps
        # No health check on the arrival node; its stop confirms nothing runs there, then
        # the origin is started again.
        check = pb.STACK_START_MODE_CHECK
        assert not [op for op in b.of_type("stack.start") if op.stack_start.mode == check]
        assert b.of_type("stack.stop") and a.of_type("stack.start")
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == na.node_id


def _deploy_wait(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    from ferryway_central.restores import model as rmodel

    monkeypatch.setattr(rmodel, "portainer_deploy_wait", lambda _h: timedelta(seconds=seconds))


def _blocked_on_both_nodes(
    env: Env, a: FakeAgent, b: FakeAgent, rid: str, origin: EnrolledNode
) -> dict[str, Any]:
    body = run_to_end(env, [a, b], rid)
    assert body["run_state"] == "failed", body["steps"]
    assert body["failure_reason"] == "rollback_blocked", body["failure_reason"]
    assert body["result"]["portainer_error"] == "deploy_unknown", body["result"]
    # Portainer may still start the stack on the arrival node: the origin is not started
    # again, and no health check goes to the arrival node.
    assert not a.of_type("stack.start")
    check = pb.STACK_START_MODE_CHECK
    assert not [op for op in b.of_type("stack.start") if op.stack_start.mode == check]
    assert ("not_restarted", "rollback_blocked") in env.alerts.events
    stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
    assert str(stack.node_id) == origin.node_id
    return body


@pytest.mark.parametrize("read_error", [False, True])
def test_portainer_deployment_never_settles_blocks_the_rollback(
    portainer_env: tuple[Env, CreatingPortainer],
    monkeypatch: pytest.MonkeyPatch,
    read_error: bool,
) -> None:
    """Still deploying, or not answering, at the end of the wait: the outcome is unknown, so
    the run is blocked (no rollback onto the origin) and a cancel is refused meanwhile."""
    env, fake = portainer_env
    fake.deploy_states = [3]
    fake.read_error = read_error
    _deploy_wait(monkeypatch, 3)
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = _portainer_restore(env, a, b, nb, copy_id)
        pump([a, b], lambda: fake.status_reads >= 1)
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 409 and r.json()["code"] == "not_cancellable", r.text
        _blocked_on_both_nodes(env, a, b, rid, na)
        assert fake.created and not b.of_type("stack.stop")


def test_lost_portainer_create_waits_before_the_arrival_stop(
    portainer_env: tuple[Env, CreatingPortainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The create reached Portainer but its answer was an error: the rollback looks the stack
    up by name before the arrival stop; still deploying at the end of the wait blocks it."""
    env, fake = portainer_env
    fake.deploy_states = [3]
    fake.create_error = True
    _deploy_wait(monkeypatch, 2)
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = _portainer_restore(env, a, b, nb, copy_id)
        body = _blocked_on_both_nodes(env, a, b, rid, na)
        steps = {st["name"]: st["state"] for st in body["steps"]}
        assert steps["recreate"] == "failed", steps
        assert not b.of_type("stack.stop")


def test_start_anyway_waits_for_portainer_after_an_unknown_deployment(
    portainer_env: tuple[Env, CreatingPortainer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision of 1 Dec: after ``deploy_unknown``, "Start anyway" is refused while
    Portainer may still deploy the stack on the arrival node; once it reports the deployment
    failed, the arrival node's inventory decides as usual."""
    env, fake = portainer_env
    fake.deploy_states = [3]
    _deploy_wait(monkeypatch, 2)
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = _portainer_restore(env, a, b, nb, copy_id)
        _blocked_on_both_nodes(env, a, b, rid, na)
        url = f"/api/v1/restores/{rid}/start-anyway"
        # Nothing runs on the arrival node yet, but Portainer still deploys there.
        env.c.advance(seconds=31)
        r = _post_while_pumping(env, [a, b], url, {"name": "example"})
        assert r.status_code == 409 and r.json()["code"] == "portainer_deploying", r.text
        # Portainer no longer answers: still refused.
        fake.read_error = True
        env.c.advance(seconds=31)
        r = _post_while_pumping(env, [a, b], url, {"name": "example"})
        assert r.status_code == 409 and r.json()["code"] == "portainer_deploying", r.text
        assert not a.of_type("stack.start")
        # The deployment failed: the origin may start.
        fake.read_error = False
        fake.deploy_states = [4]
        env.c.advance(seconds=31)
        r = _post_while_pumping(env, [a, b], url, {"name": "example"})
        assert r.status_code == 202, r.text
        pump([a, b], lambda: bool(a.of_type("stack.start")))


def _not_healthy(op: pb.Operation) -> pb.OperationResult:
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        detail="not_healthy",
        stack_start=pb.StackStartResult(
            failure=pb.STACK_FAILURE_NOT_HEALTHY,
            containers=[pb.RestoreContainerState(name="example-db-1", status="restarting")],
        ),
    )


def test_start_anyway_after_a_portainer_stack_that_was_stopped(
    portainer_env: tuple[Env, CreatingPortainer],
) -> None:
    """Portainer deployed the stack, its health check failed, the rollback stopped it on the
    arrival node and the origin's restart was not healthy: "Start anyway" is offered (the
    stack is deployed in Portainer, but its inventory shows nothing running)."""
    env, _fake = portainer_env
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a = FakeAgent(wa, answers={"stack.start": _not_healthy})
        b = FakeAgent(wb, inventory=empty_inventory(), answers={"stack.start": _not_healthy})
        rid = _portainer_restore(env, a, b, nb, copy_id)
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "failed" and body["result"]["origin_not_healthy"], body
        assert b.of_type("stack.stop"), "the rollback stopped the arrival node first"
        before = len(a.of_type("stack.start"))
        env.c.advance(seconds=31)
        r = _post_while_pumping(
            env, [a, b], f"/api/v1/restores/{rid}/start-anyway", {"name": "example"}
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: len(a.of_type("stack.start")) > before)


def test_name_conflict_after_a_lost_create_adopts_the_stack(
    portainer_env: tuple[Env, CreatingPortainer],
) -> None:
    """The first create's answer is lost before Portainer lists the stack; the retry's create
    is refused (the name is the lost create's own): the run waits for that stack and adopts
    it, never recreating it with the agent beside it."""
    env, fake = portainer_env
    fake.create_lost = True
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = _portainer_restore(env, a, b, nb, copy_id)
        pump([a, b], lambda: env.restore(rid)["phase"] == "waiting_portainer")
        assert env.restore(rid)["result"]["portainer_create_sent"] is True
        fake.create_lost = False
        fake.conflict = True
        fake.store_on_conflict = True
        r = env.client.post(f"/api/v1/restores/{rid}/portainer-retry")
        assert r.status_code == 200, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert body["recreate_route"] == "portainer", body["route_reason"]
        assert not b.of_type("restore.stack.recreate")
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == nb.node_id and stack.portainer_stack_id == 77


@pytest.mark.parametrize("aged", [False, True])
def test_name_conflict_after_a_lost_create_never_listed(
    portainer_env: tuple[Env, CreatingPortainer], monkeypatch: pytest.MonkeyPatch, aged: bool
) -> None:
    """As above, but the name stays unlisted on the arrival environment: right after the
    lost create Portainer may not have stored it yet, so the run waits; once the deployment
    wait has passed since that create, the name is someone else's: agent route."""
    env, fake = portainer_env
    fake.create_lost = True
    _deploy_wait(monkeypatch, 60)
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=empty_inventory())
        rid = _portainer_restore(env, a, b, nb, copy_id)
        pump([a, b], lambda: env.restore(rid)["phase"] == "waiting_portainer")
        fake.create_lost = False
        fake.conflict = True
        if aged:
            env.c.advance(seconds=61)
        r = env.client.post(f"/api/v1/restores/{rid}/portainer-retry")
        assert r.status_code == 200, r.text
        if not aged:
            # Too soon after the lost create: the run waits, the guard stays.
            import time

            end = time.monotonic() + 1.5
            while time.monotonic() < end:
                for agent in (a, b):
                    agent.step()
            body = env.restore(rid)
            assert body["run_state"] == "running", body["failure_reason"]
            assert body["result"]["portainer_create_sent"] is True
            assert not b.of_type("restore.stack.recreate")
            env.c.advance(seconds=61)
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert body["route_reason"] == "portainer_refused"
        assert b.of_type("restore.stack.recreate")
        assert body["result"]["portainer_create_sent"] is False


def test_cancel_before_the_portainer_create_wins(env: Env) -> None:
    """A cancel recorded before the create goes to Portainer: the create is not sent (nor
    marked sent), so the run stays cancellable and rolls back as for "created nothing"."""
    from ferryway_central.clock import utcnow

    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": lambda op: None})
        rid = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(a.of_type("restore.data")))
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        service = runtime.restores

        async def cancel_then_mark() -> bool:
            async with runtime.session_factory() as db:
                r = await db.get(Restore, UUID(rid))
                assert r is not None and r.operation_id is not None
                parent = await db.get(Operation, r.operation_id)
                assert parent is not None
                parent.cancel_requested_at = utcnow()
                await db.commit()
            return await service._mark_create_sent(UUID(rid))

        assert call(env.client, cancel_then_mark) is False
        result = env.restore(rid)["result"]
        assert "portainer_create_sent" not in result and "portainer_create_sent_at" not in result
        data = a.of_type("restore.data")[0]
        send(ws, pb.Frame(operation_result=_cancelled_result(data)))
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "cancelled", body


def test_portainer_refusal_and_outage(portainer_env: tuple[Env, CreatingPortainer]) -> None:
    env, fake = portainer_env
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)

        def outage(op: pb.Operation) -> pb.OperationResult | None:
            fake.fake.down = True  # Portainer goes down while the data is written
            return default_answer(op)

        a = FakeAgent(wa)
        b = FakeAgent(wb, inventory=empty_inventory(), answers={"restore.data": outage})
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: env.restore(rid)["phase"] == "waiting_portainer")
        parent = env.restore(rid)["operation_id"]
        assert not [lk for lk in env.rows(select(ResourceLock)) if str(lk.operation_id) == parent]
        assert not a.of_type("stack.start"), "the origin stays held while waiting"
        # A create whose answer was lost may still deploy: no switch to the agent then.
        runtime = runtime_of(env.client)

        async def create_sent(value: bool) -> None:
            async with runtime.session_factory() as db:
                r = await db.get(Restore, UUID(rid), with_for_update=True)
                assert r is not None
                r.result = {**(r.result or {}), "portainer_create_sent": value}
                await db.commit()

        call(env.client, create_sent, True)
        r = env.client.post(f"/api/v1/restores/{rid}/route", json={"route": "agent"})
        assert (r.status_code, r.json()["code"]) == (409, "portainer_create_sent"), r.text
        call(env.client, create_sent, False)
        # Portainer answers again but refuses the name: the agent recreates the stack.
        fake.fake.down = False
        fake.conflict = True
        r = env.client.post(f"/api/v1/restores/{rid}/portainer-retry")
        assert r.status_code == 200, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "succeeded", (body["failure_reason"], body["steps"])
        assert body["route_reason"] == "portainer_refused"
        assert b.of_type("restore.stack.recreate")
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert stack.portainer_stack_id is None and str(stack.node_id) == nb.node_id


# --- gates ---------------------------------------------------------------------------------------


def _start_in_place(env: Env, a: FakeAgent, copy_id: UUID, **extra: Any) -> str:
    rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
    r = env.client.post(
        f"/api/v1/restores/{rid}/start",
        json={"name": "example", "skip_safety_copy": True, **extra},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 202, r.text
    return rid


def test_waiting_backup_skipped_when_the_restore_starts(env: Env) -> None:
    from datetime import timedelta

    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        runtime = runtime_of(env.client)

        async def queue() -> UUID:
            async with runtime.session_factory() as db:
                later = (env.c.now + timedelta(hours=1)).isoformat()
                op = Operation(
                    type="backup",
                    node_id=UUID(node.node_id),
                    stack_id=UUID(env.stack_id()),
                    status="pending",
                    requested_by="system",
                    deadline_at=env.c.now + timedelta(hours=12),
                    params={"retry_at": later, "queue_deadline": later},
                )
                db.add(op)
                await db.commit()
                return op.id

        waiting = call(env.client, queue)
        a = FakeAgent(ws)
        rid = _start_in_place(env, a, copy_id, accept_warnings=["stack_busy"])
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "succeeded", body
        op = env.rows(select(Operation).where(Operation.id == waiting))[0]
        assert op.status == "skipped" and op.failure_reason == "restore_in_progress"


def test_hold_lost_turns_the_start_into_a_check(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)

        def lost(op: pb.Operation) -> pb.OperationResult | None:
            stop = a.of_type("stack.stop")[0]
            send(
                ws,
                pb.Frame(
                    resync=pb.Resync(
                        entries=[
                            pb.JournalEntry(
                                operation_id=stop.operation_id,
                                type="stack.stop",
                                state="finished",
                                stack_hold=pb.StackHoldState(
                                    hold_operation_id=stop.operation_id,
                                    stack_key="compose:example",
                                    purpose=pb.STACK_HOLD_PURPOSE_RESTORE_IN_PLACE,
                                    state="released",
                                    released_by="idle_timeout",
                                    healthy=True,
                                ),
                            )
                        ]
                    )
                ),
            )
            return default_answer(op)

        a = FakeAgent(ws, answers={"restore.data": lost})
        rid = _start_in_place(env, a, copy_id)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "hold_lost", body
        assert a.of_type("stack.start")[0].stack_start.mode == pb.STACK_START_MODE_CHECK


def test_admin_close_of_an_unknown_child(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": lambda op: None})
        rid = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(a.of_type("restore.data")))
        data = UUID(a.of_type("restore.data")[0].operation_id)
        # The agent's "accepted" frame is handled first: handled after ``to_unknown`` it would
        # revive the child (a sign of life), and the close below would be refused.
        wait_until(
            lambda: env.rows(select(Operation).where(Operation.id == data))[0].status == "running",
            10,
        )
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        call(env.client, runtime.restores.to_unknown, [data], "node_silent")
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{rid}/children/{data}/close",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed", body
        assert a.of_type("stack.start"), "the failure path starts the stack"
        # No result from the agent: every target may be partly written.
        items = a.of_type("restore.data")[0].restore_data.items
        targets = sorted({i.target or i.source for i in items})
        assert env.alerts.data_failed == [(targets, "running")]


def test_undo_restores_the_safety_copy(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        failures = {"left": 1}

        def data_fails_once(op: pb.Operation) -> pb.OperationResult | None:
            if failures["left"]:
                failures["left"] -= 1
                return pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    detail="restic",
                    restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
                )
            return default_answer(op)

        a = FakeAgent(ws, answers={"restore.data": data_fails_once})
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "data_failed" and body["safety_copy_id"], body
        safety = body["safety_copy_id"]
        assert len(a.of_type("backup")) == 1

        r = env.client.post(f"/api/v1/restores/{rid}/undo")
        assert r.status_code == 201, r.text
        undo = str(r.json()["restore_id"])
        pump([a], lambda: env.restore(undo)["state"] == "ready")
        plan_body = env.restore(undo)
        assert plan_body["copy_id"] == safety and plan_body["mode"] == "in_place"
        # The safety copy of an undo is skipped even when the request does not say so.
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{undo}/start",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a], undo)
        assert body["run_state"] == "succeeded", body
        assert body["skip_safety_copy"] is True and body["result"]["undo_of"] == rid, body
        assert len(a.of_type("backup")) == 1, "no second safety copy"
        assert a.of_type("restore.data")[-1].restore_data.snapshot_id == a.backup_snapshot


def test_plan_update_cancel_and_unknown_backup(env: Env) -> None:
    from ferryway_central.clock import utcnow
    from ferryway_central.restores.service import open_copies

    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        checks = len(a.of_type("restore.data.check"))
        assert checks >= 1
        # Changing the items runs the checks again.
        r = env.client.patch(
            f"/api/v1/restores/{rid}",
            json={
                "items": [{"kind": "bind", "source": "/srv/example/app/data", "selected": False}]
            },
        )
        assert r.status_code == 200, r.text
        pump([a], lambda: env.restore(rid)["state"] == "ready")
        assert len(a.of_type("restore.data.check")) > checks
        items = {i["source"]: i for i in env.restore(rid)["items"]}
        assert items["/srv/example/app/data"]["selected"] is False
        assert items["example_pgdata"]["selected"] is not False
        # A draft protects no copy (stage 9).
        runtime = runtime_of(env.client)

        async def protected() -> list[UUID]:
            async with runtime.session_factory() as db:
                return await open_copies(db, REPO_ID)

        assert call(env.client, protected) == []

        # A backup of the stack whose outcome is unknown refuses the start; nothing is spent.
        stack_id = UUID(env.stack_id())

        async def unknown_backup() -> None:
            async with runtime.session_factory() as db:
                stack = await db.get(Stack, stack_id)
                assert stack is not None
                db.add(
                    Operation(
                        type="backup",
                        node_id=stack.node_id,
                        stack_id=stack.id,
                        status="unknown",
                        requested_by="system",
                        params={},
                        deadline_at=utcnow(),
                        created_at=utcnow(),
                    )
                )
                await db.commit()

        call(env.client, unknown_backup)
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 409 and r.json()["code"] == "outcome_unknown", r.text
        assert not env.rows(select(Operation).where(Operation.type == "restore"))
        # Cancelling a plan discards it; it can no longer be changed.
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 200 and r.json()["state"] == "discarded", r.text
        r = env.client.patch(f"/api/v1/restores/{rid}", json={"items": []})
        assert r.status_code == 409 and r.json()["code"] == "not_draft", r.text


def _cancelled_result(op: pb.Operation) -> pb.OperationResult:
    return pb.OperationResult(
        operation_id=op.operation_id,
        outcome=pb.OPERATION_OUTCOME_CANCELLED,
        detail="cancelled",
        restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_CANCELLED),
    )


def test_cancel_during_the_write_starts_the_stack(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": lambda op: None})
        rid = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(a.of_type("restore.data")))
        data = a.of_type("restore.data")[0]
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 200, r.text
        pump([a], lambda: data.operation_id in a.cancels)
        send(ws, pb.Frame(operation_result=_cancelled_result(data)))
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "cancelled", body
        start = a.of_type("stack.start")
        assert start and start[0].stack_start.mode == pb.STACK_START_MODE_HELD
        assert not env.rows(select(ResourceLock))
        assert "restore.cancel" in [e.action for e in env.rows(select(AuditEntry))]
        # The agent lists no item: it stopped before looking at any, nothing was written.
        assert "data_failed" not in env.alerts.kinds()
        # The start is not cancellable, a finished restore neither.
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 409 and r.json()["code"] == "finished", r.text


def test_cancel_mid_write_raises_the_partial_write_alert(env: Env) -> None:
    """Decision of 11 Dec: a cancel that stops restic mid-write leaves the item partly
    written, like a failure: the stack is started again with the lasting alert."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws, answers={"restore.data": lambda op: None})
        rid = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(a.of_type("restore.data")))
        data = a.of_type("restore.data")[0]
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 200, r.text
        pump([a], lambda: data.operation_id in a.cancels)
        result = _cancelled_result(data)
        result.restore_data.items.extend(_item_results(data, 1))
        send(ws, pb.Frame(operation_result=result))
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "cancelled", body
        assert a.of_type("stack.start")
        assert env.alerts.data_failed == [([_first_target(data)], "running")]


def test_full_stack_cancel_during_the_write_rolls_back(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)
        a = FakeAgent(wa)
        b = FakeAgent(wb, inventory=empty_inventory(), answers={"restore.data": lambda op: None})
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: bool(b.of_type("restore.data")))
        assert a.of_type("stack.stop"), "the origin is held before the write"
        data = b.of_type("restore.data")[0]
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 200, r.text
        pump([a, b], lambda: data.operation_id in b.cancels)
        send(wb, pb.Frame(operation_result=_cancelled_result(data)))
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "cancelled", (body["failure_reason"], body["steps"])
        # Nothing recreated on B; the origin is started again from its hold; no switch.
        assert not b.of_type("restore.stack.recreate")
        start = a.of_type("stack.start")
        hold = a.of_type("stack.stop")[0].operation_id
        assert start and start[0].stack_start.hold_operation_id == hold
        stack = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack.node_id) == na.node_id
        assert not env.rows(select(StackNodeHistory))
        assert not env.rows(select(ResourceLock))


def test_full_stack_needs_every_non_empty_target_confirmed(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)

        def not_empty(op: pb.Operation) -> pb.OperationResult | None:
            items = [
                pb.RestoreItemResult(kind=i.kind, source=i.source, target=i.target, was_empty=False)
                for i in op.restore_data_check.items
            ]
            return ok(
                op,
                restore_data_check=pb.RestoreDataResult(
                    failure=pb.RESTORE_FAILURE_NONE, items=items
                ),
            )

        a = FakeAgent(wa)
        b = FakeAgent(wb, inventory=empty_inventory(), answers={"restore.data.check": not_empty})
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        checks = {c["id"]: c for c in env.restore(rid)["checks"]}
        targets = checks["targets"]["params"]["targets"]
        assert targets, checks["targets"]
        yellow = [c for c, v in checks.items() if v["level"] == "yellow"]
        body = {"name": "example", "accept_warnings": yellow}
        r = env.client.post(
            f"/api/v1/restores/{rid}/start", json=body, headers=step_up(env.c, env.admin.secret)
        )
        assert r.status_code == 409 and r.json()["code"] == "unconfirmed", r.text
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={**body, "confirm_nonempty": targets},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body_ = run_to_end(env, [a, b], rid)
        assert body_["run_state"] == "succeeded", body_["failure_reason"]
        # Only the ticked targets may be written while not empty (point 20), item by item.
        data = b.of_type("restore.data")[0].restore_data
        assert not data.overwrite_nonempty
        flagged = {i.target or i.source for i in data.items if i.overwrite_nonempty}
        assert flagged == set(targets), (flagged, targets)
        check = b.of_type("restore.data.check")[0].restore_data_check
        assert not any(i.overwrite_nonempty for i in check.items)


# --- review fixes --------------------------------------------------------------------------------


def _hold_node(env: Env, node_id: UUID) -> UUID:
    """Another operation holds the node's lock (as a backup of another stack would)."""
    from ferryway_central.db.models_operations import LockMode, LockResource

    runtime = runtime_of(env.client)

    async def go() -> UUID:
        async with runtime.session_factory() as db:
            op = Operation(
                type="inventory",
                node_id=node_id,
                status="running",
                requested_by="system",
                deadline_at=env.c.now + timedelta(days=1),
            )
            db.add(op)
            await db.flush()
            db.add(
                ResourceLock(
                    resource_type=LockResource.NODE.value,
                    resource_id=node_id,
                    operation_id=op.id,
                    mode=LockMode.EXCLUSIVE.value,
                )
            )
            await db.commit()
            return op.id

    result: UUID = call(env.client, go)
    return result


def _release_node(env: Env, op_id: UUID) -> None:
    from sqlalchemy import delete

    runtime = runtime_of(env.client)

    async def go() -> None:
        async with runtime.session_factory() as db:
            await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op_id))
            await db.commit()

    call(env.client, go)


def test_cancel_while_waiting_for_portainer_takes_every_lock_first(
    portainer_env: tuple[Env, CreatingPortainer],
) -> None:
    env, fake = portainer_env
    na, nb = _portainer_nodes(env)
    with _session(env, na, "OTHER:ENGINE:ID") as wa, _session(env, nb, fx.ENGINE_ID) as wb:
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        _matched(env, nb)
        copy_id = add_copy(env.client)

        def outage(op: pb.Operation) -> pb.OperationResult | None:
            fake.fake.down = True
            return default_answer(op)

        a = FakeAgent(wa)
        b = FakeAgent(wb, inventory=empty_inventory(), answers={"restore.data": outage})
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: env.restore(rid)["phase"] == "waiting_portainer")
        blocker = _hold_node(env, UUID(na.node_id))
        r = env.client.post(f"/api/v1/restores/{rid}/cancel")
        assert r.status_code == 200, r.text
        # The origin's lock is taken by someone else: the run stays paused, nothing is sent.
        for _ in range(40):
            a.step(0.05)
            b.step(0.05)
        assert env.restore(rid)["phase"] == "waiting_portainer"
        assert not b.of_type("stack.stop") and not a.of_type("stack.start")
        _release_node(env, blocker)
        body = run_to_end(env, [a, b], rid)
        assert body["run_state"] == "cancelled", (body["failure_reason"], body["steps"])
        # The rollback as for "created nothing": the arrival stop, then the origin start.
        stop = b.of_type("stack.stop")[0].stack_stop
        assert stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE and stop.set_restart_policy_no
        start = a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD
        assert start.hold_operation_id == a.of_type("stack.stop")[0].operation_id
        parent = body["operation_id"]
        assert not [lk for lk in env.rows(select(ResourceLock)) if str(lk.operation_id) == parent]


def _post_while_pumping(env: Env, agents: list[FakeAgent], url: str, body: dict[str, Any]) -> Any:
    """A request that waits for a node (start anyway reads a fresh inventory) while the
    fake agents answer."""
    out: list[Any] = []
    headers = step_up(env.c, env.admin.secret)
    worker = threading.Thread(
        target=lambda: out.append(env.client.post(url, json=body, headers=headers))
    )
    worker.start()
    pump(agents, lambda: bool(out), 60)
    worker.join()
    return out[0]


def test_start_anyway_after_rollback_blocked(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)

        def failed(op: pb.Operation) -> pb.OperationResult | None:
            if op.type == "restore.stack.recreate":
                return pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    detail="start",
                    restore_stack_recreate=pb.RestoreStackRecreateResult(
                        failure=pb.RESTORE_FAILURE_START,
                        stack_key="compose:example",
                        containers=[pb.RestoreContainerState(name="example-app-1")],
                    ),
                )
            return pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_FAILED,
                detail="docker",
                stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_DOCKER),
            )

        a = FakeAgent(wa)
        b = FakeAgent(
            wb,
            inventory=empty_inventory(),
            answers={"restore.stack.recreate": failed, "stack.stop": failed},
        )
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["failure_reason"] == "rollback_blocked", body
        assert not a.of_type("stack.start")
        url = f"/api/v1/restores/{rid}/start-anyway"
        # A fresh inventory of the arrival node shows the stack running: refused.
        env.c.advance(seconds=31)
        b.inventory = fx.default_inventory(inventory_id="inv-arrival")
        r = _post_while_pumping(env, [a, b], url, {"name": "example"})
        assert r.status_code == 409 and r.json()["code"] == "arrival_running", r.text
        assert not a.of_type("stack.start")
        # Nothing runs there any more: the origin's hold is released (HELD, not LISTED).
        env.c.advance(seconds=31)
        b.inventory = empty_inventory()
        r = _post_while_pumping(env, [a, b], url, {"name": "example"})
        assert r.status_code == 202, r.text
        pump([a, b], lambda: bool(a.of_type("stack.start")))
        start = a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD
        assert start.hold_operation_id == a.of_type("stack.stop")[0].operation_id
        assert list(start.containers) == ["example-app-1", "example-db-1"]
        pump([a, b], lambda: ("restarted", na.node_id) in env.alerts.events)
        actions = [e.action for e in env.rows(select(AuditEntry))]
        assert actions.count("restore.start_anyway") == 1
        password = b.of_type("restore.data")[0].restore_data.repository.password
    _assert_no_leak(env, caplog, password)  # mode 3, agent route


def test_remnant_stop_after_purge_and_backoff(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)
        a = FakeAgent(wa)
        b = FakeAgent(
            wb,
            inventory=empty_inventory(),
            answers={
                "restore.stack.recreate": lambda op: (
                    setattr(b, "inventory", fx.default_inventory()) or default_answer(op)
                )
            },
        )
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        assert run_to_end(env, [a, b], rid)["run_state"] == "succeeded"
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        purged = call(env.client, runtime.restores.purge, env.c.now + timedelta(days=181))
        assert purged == 1
        claims = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert [(str(cl.node_id), cl.kind, cl.restore_id) for cl in claims] == [
            (na.node_id, "remnant", None)
        ]
        # The remnant runs on node A: stopped again although its restore is gone. The stop
        # fails; the next inventories within the hour neither repeat it nor alert again.
        a.answers["stack.stop"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_DOCKER),
        )
        stops = len(a.of_type("stack.stop"))
        send(wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-left-1")))
        pump([a, b], lambda: len(a.of_type("stack.stop")) == stops + 1)
        assert a.of_type("stack.stop")[-1].stack_stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE
        assert a.of_type("stack.stop")[-1].stack_stop.keep_stopped  # also without the restore
        remnant_op = UUID(a.of_type("stack.stop")[-1].operation_id)
        wait_until(
            lambda: (
                env.rows(select(Operation).where(Operation.id == remnant_op))[0].status == "failed"
            )
        )
        # Not stopped: the critical alert says so, although the restore is gone.
        wait_until(lambda: "two_nodes" in env.alerts.kinds())
        assert ("two_nodes", na.node_id) in env.alerts.events
        alerts = env.alerts.kinds().count("running_left")
        send(wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-left-2")))
        for _ in range(20):
            a.step(0.05)
        assert len(a.of_type("stack.stop")) == stops + 1
        assert env.alerts.kinds().count("running_left") == alerts
        assert env.alerts.kinds().count("two_nodes") == 1
        env.c.advance(seconds=3700)
        send(wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-left-3")))
        pump([a, b], lambda: len(a.of_type("stack.stop")) == stops + 2)
        # "Forget" closes the remnant (typed name); the hour above ended the session.
        login(env.client, env.c, ADMIN_NAME, ADMIN_PASSWORD, env.admin.secret)
        claim = claims[0].id
        url = f"/api/v1/stacks/{env.stack_id()}/claims/{claim}/forget"
        r = env.client.post(url, json={"name": "wrong"})
        assert r.status_code == 422, r.text
        r = env.client.post(url, json={"name": "example"})
        assert r.status_code == 200 and r.json()["state"] == "forgotten", r.text
        closed = env.rows(select(StackKeyClaim).where(StackKeyClaim.id == claim))[0]
        assert closed.closed_reason == "forgotten"
        assert env.client.get(f"/api/v1/stacks/{env.stack_id()}/claims").json()["claims"] == []
        assert "restore.claim_forget" in [e.action for e in env.rows(select(AuditEntry))]


def _moved_to_b(
    env: Env,
    wa: Any,
    wb: Any,
    target: str,
    a_answers: dict[str, Any] | None = None,
    b_answers: dict[str, Any] | None = None,
) -> tuple[FakeAgent, FakeAgent, str]:
    """The example stack restored from node A to node B (mode 3), run to its end."""
    setup_node(env, wa)
    send(wb, pb.Frame(inventory=empty_inventory()))
    copy_id = add_copy(env.client)
    a = FakeAgent(wa, answers=a_answers or {})
    b = FakeAgent(
        wb,
        inventory=empty_inventory(),
        answers={
            "restore.stack.recreate": lambda op: (
                setattr(b, "inventory", fx.default_inventory()) or default_answer(op)
            ),
            **(b_answers or {}),
        },
    )
    rid = plan(
        env,
        [a, b],
        stack_id=env.stack_id(),
        copy_id=str(copy_id),
        mode="full_stack",
        target_node_id=target,
    )
    yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
    r = env.client.post(
        f"/api/v1/restores/{rid}/start",
        json={"name": "example", "accept_warnings": yellow},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 202, r.text
    run_to_end(env, [a, b], rid)
    return a, b, rid


def test_remnant_that_cannot_be_stopped_is_a_critical_alert(env: Env) -> None:
    """The stack runs on the node a restore moved it from and the agent there refuses the stop
    (HELD, as an agent before the re-stop answers): never only "it is being stopped again"."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        a, b, rid = _moved_to_b(env, wa, wb, nb.node_id)
        assert env.restore(rid)["run_state"] == "succeeded"
        assert "two_nodes" not in env.alerts.kinds()
        # The restore's own stop of the origin is undone when it fails.
        assert not a.of_type("stack.stop")[0].stack_stop.keep_stopped
        a.answers["stack.stop"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_HELD),
        )
        send(wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-again-1")))
        pump([a, b], lambda: "two_nodes" in env.alerts.kinds())
        assert ("two_nodes", na.node_id) in env.alerts.events
        assert a.of_type("stack.stop")[-1].stack_stop.keep_stopped
        claim = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))[0]
        assert claim.stopped_at is None  # it was not stopped
        # An hour later the stop is tried again; it works: the alert is closed.
        first = a.of_type("stack.stop")[0].operation_id
        a.answers["stack.stop"] = lambda op: ok(
            op,
            stack_stop=pb.StackStopResult(
                failure=pb.STACK_FAILURE_NONE,
                held=True,
                stopped=["example-app-1"],
                hold_operation_id=first,
            ),
        )
        env.c.advance(seconds=3700)
        send(wa, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-again-2")))
        pump([a, b], lambda: "left_stopped" in env.alerts.kinds())
        assert env.alerts.kinds().count("two_nodes") == 1
        claim = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))[0]
        assert claim.stopped_at is not None


def _claim_on(env: Env, node: EnrolledNode) -> UUID:
    """The example stack left on ``node`` by a restore: an open remnant claim."""
    runtime = runtime_of(env.client)

    async def add() -> UUID:
        async with runtime.session_factory() as db:
            row = StackKeyClaim(
                node_id=UUID(node.node_id),
                key="compose:example",
                stack_id=UUID(env.stack_id()),
                kind="remnant",
            )
            db.add(row)
            await db.commit()
            return row.id

    return call(env.client, add)


def _remnant_stops(env: Env) -> list[Operation]:
    return env.rows(
        select(Operation).where(Operation.type == "stack.stop").order_by(Operation.created_at)
    )


def _sweep(env: Env) -> None:
    runtime = runtime_of(env.client)
    assert runtime.restores is not None
    call(env.client, runtime.restores.sweep, env.c.now)


def test_remnant_stop_whose_outcome_the_node_lost_ends_and_is_tried_again(env: Env) -> None:
    """The agent accepted the stop and lost it (its state is gone): the node's Resync does not
    know it. The stop must not stay unknown for ever, which would block every later one."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _):
        setup_node(env, wa)
    _claim_on(env, nb)
    with agent_session(env.agent, nb) as (wb, _):
        b = FakeAgent(wb, answers={"stack.stop": lambda op: None})
        send(wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-lost-1")))
        pump([b], lambda: len(b.of_type("stack.stop")) == 1)
        wait_until(lambda: _remnant_stops(env)[0].status == "running")
    wait_until(lambda: _remnant_stops(env)[0].status == "unknown")
    env.c.advance(seconds=60)
    with agent_session(env.agent, nb) as (wb, _):  # the Resync lists nothing
        b = FakeAgent(wb)
        wait_until(lambda: _remnant_stops(env)[0].detail == "not in the node's journal")
        _sweep(env)
        assert [o.status for o in _remnant_stops(env)] == ["unknown"], "not before an hour"
        env.c.advance(seconds=3700)
        _sweep(env)
        [stop] = _remnant_stops(env)
        assert (stop.status, stop.failure_reason) == ("failed", "outcome_lost")
        locks = env.rows(select(ResourceLock).where(ResourceLock.operation_id == stop.id))
        assert locks == []
        wait_until(lambda: ("two_nodes", nb.node_id) in env.alerts.events)
        # It waited an hour already: the next inventory tries again, without another hour.
        send(wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-lost-2")))
        pump([b], lambda: len(b.of_type("stack.stop")) == 1)
        assert b.of_type("stack.stop")[0].operation_id != str(stop.id)
        pump([b], lambda: "left_stopped" in env.alerts.kinds())


def test_remnant_stop_with_an_unknown_outcome_waits_for_a_resync(env: Env) -> None:
    """Without a Resync that lacks it, the outcome may still arrive: only the alert."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _):
        setup_node(env, wa)
    _claim_on(env, nb)
    with agent_session(env.agent, nb) as (wb, _):
        b = FakeAgent(wb, answers={"stack.stop": lambda op: None})
        send(wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-wait-1")))
        pump([b], lambda: len(b.of_type("stack.stop")) == 1)
        wait_until(lambda: _remnant_stops(env)[0].status == "running")
    wait_until(lambda: _remnant_stops(env)[0].status == "unknown")
    env.c.advance(seconds=3700)
    _sweep(env)
    wait_until(lambda: "two_nodes" in env.alerts.kinds())
    env.c.advance(seconds=36000)
    _sweep(env)
    assert [o.status for o in _remnant_stops(env)] == ["unknown"]


def test_remnant_stop_refused_as_busy_for_ever_fails(env: Env) -> None:
    """An agent that cannot write its state directory answers BUSY every time."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _):
        setup_node(env, wa)
    _claim_on(env, nb)
    with agent_session(env.agent, nb) as (wb, _):
        b = FakeAgent(wb, busy={"stack.stop"})
        send(wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-busy-1")))
        for n in range(1, 4):
            pump([b], lambda n=n: len(b.of_type("stack.stop")) >= n)  # type: ignore[misc]
            wait_until(lambda: _remnant_stops(env)[0].status == "pending")
            assert "two_nodes" not in env.alerts.kinds()
            env.c.advance(minutes=14)
            _sweep(env)
        pump([b], lambda: _remnant_stops(env)[0].status == "failed")
        [stop] = _remnant_stops(env)
        assert stop.failure_reason == "node_busy"
        assert env.rows(select(ResourceLock).where(ResourceLock.operation_id == stop.id)) == []
        wait_until(lambda: ("two_nodes", nb.node_id) in env.alerts.events)
        # Tried again after the usual hour, not at once.
        send(wb, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-busy-2")))
        for _ in range(20):
            b.step(0.05)
        assert len(_remnant_stops(env)) == 1


def test_a_new_claim_does_not_wait_for_the_stop_of_an_older_one(env: Env) -> None:
    """The hour between two stops counts the stops of the same claim that were sent."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _):
        setup_node(env, wa)
    runtime = runtime_of(env.client)
    assert runtime.restores is not None
    claim_id = _claim_on(env, nb)

    async def old(claim: str, reason: str, sent: bool) -> None:
        async with runtime.session_factory() as db:
            db.add(
                Operation(
                    type="stack.stop",
                    node_id=UUID(nb.node_id),
                    stack_id=UUID(env.stack_id()),
                    status="failed",
                    failure_reason=reason,
                    requested_by="system",
                    params={"remnant_claim": claim},
                    deadline_at=env.c.now,
                    sent_at=env.c.now if sent else None,
                    finished_at=env.c.now,
                    created_at=env.c.now,
                )
            )
            await db.commit()

    call(env.client, old, str(uuid4()), "stop", True)  # another claim's
    call(env.client, old, str(claim_id), "central_restarted", False)  # never sent
    call(env.client, runtime.restores.stop_remnant, claim_id)
    assert len(_remnant_stops(env)) == 3


def test_start_anyway_the_node_never_ran_says_so(env: Env) -> None:
    """BUSY until the limit: the alert must not say that the stack was started."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(
            ws,
            answers={
                "stack.start": lambda op: pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    stack_start=pb.StackStartResult(failure=pb.STACK_FAILURE_NOT_HEALTHY),
                )
            },
        )
        rid = _start_in_place(env, a, copy_id)
        assert run_to_end(env, [a], rid)["failure_reason"] == "not_healthy"
        a.busy = {"stack.start"}
        starts = len(a.of_type("stack.start"))
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{rid}/start-anyway",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        for n in range(1, 4):
            pump([a], lambda n=n: len(a.of_type("stack.start")) >= starts + n)  # type: ignore[misc]
            op_id = UUID(a.of_type("stack.start")[-1].operation_id)
            this = select(Operation).where(Operation.id == op_id)
            # The answer is handled before the clock moves.
            wait_until(lambda this=this: env.rows(this)[0].status in ("pending", "failed"))  # type: ignore[misc]
            env.c.advance(minutes=16)
            _sweep(env)
        pump([a], lambda: ("not_restarted", "start_anyway_not_run") in env.alerts.events)
        assert ("not_restarted", "start_anyway_not_healthy") not in env.alerts.events


@pytest.mark.parametrize("stopped", [True, False])
def test_origin_under_an_earlier_hold_is_started_through_it(env: Env, stopped: bool) -> None:
    """The agent stopped the origin under a relocate hold it already had: the start names that
    hold, not the stop, also when the stop failed partway (the agent starts nothing itself)."""
    na, nb = two_nodes(env)
    hold = str(uuid4())

    def stop(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_SUCCEEDED if stopped else pb.OPERATION_OUTCOME_FAILED,
            stack_stop=pb.StackStopResult(
                failure=pb.STACK_FAILURE_NONE if stopped else pb.STACK_FAILURE_STOP,
                held=True,
                hold_operation_id=hold,
                stopped=["example-app-1"],
            ),
        )

    def lost(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
        )

    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        a, b, rid = _moved_to_b(
            env, wa, wb, nb.node_id, {"stack.stop": stop}, {"restore.data": lost}
        )
        body = env.restore(rid)
        assert body["run_state"] == "failed", body
        if not stopped:
            assert body["failure_reason"] == "origin_stop_failed", body["failure_reason"]
            assert not b.of_type("restore.data")
        [start] = a.of_type("stack.start")
        assert start.stack_start.mode == pb.STACK_START_MODE_HELD
        assert start.stack_start.hold_operation_id == hold


def test_restart_never_sends_a_pending_forward_child(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        held: list[pb.Operation] = []

        def wait(op: pb.Operation) -> pb.OperationResult | None:
            held.append(op)
            return None

        a = FakeAgent(ws, answers={"restore.data": wait})
        rid = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(held))
        data = UUID(held[0].operation_id)
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        restores = runtime.restores

        async def restart_before_sending() -> None:
            # As if the central had stopped right after creating the child: still pending.
            async with runtime.session_factory() as db:
                op = await db.get(Operation, data)
                assert op is not None
                op.status, op.sent_at, op.started_at = "pending", None, None
                op.params = {**(op.params or {}), "retry_at": "2999-01-01T00:00:00+00:00"}
                await db.commit()
            await restores.recover()

        call(env.client, restart_before_sending)
        body = run_to_end(env, [a], rid)
        assert body["failure_reason"] == "central_restarted", (body["steps"], body["result"])
        op = env.rows(select(Operation).where(Operation.id == data))[0]
        assert op.status == "failed" and op.failure_reason == "central_restarted"
        assert len(a.of_type("restore.data")) == 1, "never sent again"
        assert a.of_type("stack.start"), "the failure path starts the stack"


# --- recovery hold (stage 11, Resolved 22) -----------------------------------------------------


def _hold_from(env: Env, since: datetime) -> None:
    """The setting a restore from the catalog writes (rows created before ``since`` came with
    the catalog)."""
    from ferryway_central import settings_store
    from ferryway_central.recovery import hold

    runtime = runtime_of(env.client)

    async def put() -> None:
        async with runtime.session_factory() as db:
            value = hold.initial_value(
                snapshot_id="0" * 16, catalog_created_at=since - timedelta(minutes=5), now=since
            )
            await settings_store.set_value(db, hold.HOLD, value)
            await db.commit()

    call(env.client, put)


def _release_hold(env: Env) -> None:
    from ferryway_central.recovery import hold

    runtime = runtime_of(env.client)

    async def release() -> None:
        async with runtime.session_factory() as db:
            assert await hold.release(db) is not None
            await db.commit()

    call(env.client, release)


def test_recovery_hold_closes_a_restore_open_in_the_catalog(env: Env) -> None:
    """A restore open in the restored catalog was asked of the old central: it ends failed
    ``recovery_hold`` with no forward or rollback step on the node, as does a standalone child
    queued in the catalog; "start anyway", asked of this central, still goes out."""
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        held: list[pb.Operation] = []

        def wait(op: pb.Operation) -> pb.OperationResult | None:
            held.append(op)
            return None

        a = FakeAgent(ws, answers={"restore.data": wait})
        rid = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(held))
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        restores = runtime.restores

        async def queue_standalone_stop() -> UUID:
            async with runtime.session_factory() as db:
                op = Operation(
                    type="stack.stop",
                    node_id=UUID(node.node_id),
                    stack_id=UUID(env.stack_id()),
                    status="pending",
                    requested_by="system",
                    deadline_at=env.c.now + timedelta(hours=1),
                    params={"retry_at": "2999-01-01T00:00:00+00:00"},
                )
                db.add(op)
                await db.commit()
                return op.id

        stop_id = call(env.client, queue_standalone_stop)
        _hold_from(env, env.c.now + timedelta(minutes=1))
        call(env.client, restores.recover)  # as the restore from the catalog does
        # Closed here, or already by the restore sweep (every 2 s), whose advance closes it.
        assert call(env.client, restores.close_inherited) in (0, 1)
        ends = env.rows(select(AuditEntry).where(AuditEntry.action == "restore.end"))
        assert [e.detail["reason"] for e in ends if e.detail["restore"] == rid] == ["recovery_hold"]
        body = env.restore(rid)
        assert (body["run_state"], body["failure_reason"]) == ("failed", "recovery_hold"), body
        stop = env.rows(select(Operation).where(Operation.id == stop_id))[0]
        assert (stop.status, stop.failure_reason) == ("failed", "central_restarted")
        parent = env.rows(select(Restore).where(Restore.id == UUID(rid)))[0].operation_id
        assert env.rows(select(ResourceLock).where(ResourceLock.operation_id == parent)) == []
        # The node had accepted the write (decision of 11 Dec, partial write): this central
        # cannot tell how far it got, so the stack, left stopped, is alerted on every target.
        assert env.alerts.kinds().count("data_failed") == 1
        ((targets, state),) = env.alerts.data_failed
        assert targets and state == "stopped"
        # The write ends on the node (Resync): the closed restore takes no step from it.
        send(
            ws,
            pb.Frame(
                resync=pb.Resync(
                    entries=[
                        pb.JournalEntry(
                            operation_id=held[0].operation_id,
                            type="restore.data",
                            state="finished",
                            outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                            restore_result=ok(
                                held[0],
                                restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_NONE),
                            ),
                        )
                    ]
                )
            ),
        )
        call(env.client, restores.sweep)
        for _ in range(40):
            a.step(0.05)
        assert not a.of_type("stack.start"), "no rollback start of a restore of the catalog"
        assert env.restore(rid)["failure_reason"] == "recovery_hold"
        # "Start anyway" is asked of this central (after the hold began): it goes out.
        env.c.advance(minutes=2)
        r = env.client.post(
            f"/api/v1/restores/{rid}/start-anyway",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a], lambda: bool(a.of_type("stack.start")))
        assert str(stop_id) not in [op.operation_id for op in a.of_type("stack.stop")]


def test_recovery_hold_alerts_a_remnant_without_stopping_it(env: Env) -> None:
    """While held, a remnant found running is alerted (variant "left running"), once an hour,
    and not stopped: the old central may have closed that claim after the catalog copy."""
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _):
        setup_node(env, wa)
    runtime = runtime_of(env.client)
    assert runtime.restores is not None
    restores = runtime.restores

    async def claim() -> UUID:
        async with runtime.session_factory() as db:
            row = StackKeyClaim(
                node_id=UUID(nb.node_id),
                key="compose:example",
                stack_id=UUID(env.stack_id()),
                kind="remnant",
            )
            db.add(row)
            await db.commit()
            return row.id

    claim_id = call(env.client, claim)
    _hold_from(env, env.c.now - timedelta(minutes=1))

    def stops() -> list[Any]:
        return env.rows(select(Operation).where(Operation.type == "stack.stop"))

    call(env.client, restores.stop_remnant, claim_id)
    call(env.client, restores.stop_remnant, claim_id)
    assert stops() == []
    assert env.alerts.kinds() == ["running_left_held"]
    left = env.rows(select(StackKeyClaim).where(StackKeyClaim.id == claim_id))[0]
    assert left.stopped_at is None
    env.c.advance(seconds=3700)
    call(env.client, restores.stop_remnant, claim_id)
    assert env.alerts.kinds() == ["running_left_held"] * 2
    assert "restore.remnant_stopped" not in [e.action for e in env.rows(select(AuditEntry))]
    # Confirmed: the remnant is stopped as in stage 10.
    _release_hold(env)
    call(env.client, restores.stop_remnant, claim_id)
    assert len(stops()) == 1
    assert env.alerts.kinds()[-1] == "running_left"


OBSERVER_PASSWORD = "test-only-user-pass-1"  # noqa: S105 - fake test value


def test_observers_cannot_act_on_restores(env: Env) -> None:
    r = env.client.post(
        "/api/v1/users",
        json={"username": "observer-example", "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 201, r.text
    some = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
    calls = [
        ("post", "/api/v1/restores", {"stack_id": some, "copy_id": some, "mode": "in_place"}),
        ("patch", f"/api/v1/restores/{some}", {"items": []}),
        ("post", f"/api/v1/restores/{some}/check", None),
        ("post", f"/api/v1/restores/{some}/start", {"name": "example"}),
        ("post", f"/api/v1/restores/{some}/cancel", None),
        ("post", f"/api/v1/restores/{some}/portainer-retry", None),
        ("post", f"/api/v1/restores/{some}/route", {"route": "agent_description"}),
        ("post", f"/api/v1/restores/{some}/start-anyway", {"name": "example"}),
        ("post", f"/api/v1/restores/{some}/retry", None),
        ("post", f"/api/v1/restores/{some}/undo", None),
        ("post", f"/api/v1/restores/{some}/children/{some}/close", {"name": "example"}),
        ("post", f"/api/v1/stacks/{some}/claims/{some}/forget", {"name": "example"}),
    ]
    with other_client(env.client, headers=dict(CSRF)) as browser:
        enrol_user(browser, env.c, "observer-example", OBSERVER_PASSWORD)
        # Signed in: reading works, so each 403 below is the role's refusal.
        assert browser.get("/api/v1/restores").status_code == 200
        for method, url, body in calls:
            r = getattr(browser, method)(url, **({"json": body} if body is not None else {}))
            assert r.status_code == 403, (url, r.status_code, r.text)


def test_network_comparison() -> None:
    from ferryway_central.restores.service import _network_differs

    want = {
        "driver": "macvlan",
        "options": {"parent": "eth0"},
        "ipam": [{"subnet": "192.0.2.0/24", "gateway": "192.0.2.1", "ip_range": ""}],
    }
    same = {
        "driver": "macvlan",
        "parent": "eth0",
        "ipam": [{"subnet": "192.0.2.0/24", "gateway": "192.0.2.1", "ip_range": ""}],
    }
    assert not _network_differs(same, want)
    assert _network_differs({**same, "driver": "bridge"}, want)
    assert _network_differs({**same, "parent": "eth1"}, want)
    other_subnet = [{"subnet": "198.51.100.0/24", "gateway": "198.51.100.1", "ip_range": ""}]
    assert _network_differs({**same, "ipam": other_subnet}, want)
    other_gw = [{"subnet": "192.0.2.0/24", "gateway": "192.0.2.254", "ip_range": ""}]
    assert _network_differs({**same, "ipam": other_gw}, want)
    # Settings the copy left to Docker are not compared.
    assert not _network_differs(
        {"driver": "bridge", "ipam": other_subnet},
        {
            "driver": "bridge",
            "options": {},
            "ipam": [],
        },
    )


def test_two_restores_compete_for_one_node(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        other_key = next(k for k in env.stacks if k != "compose:example")
        other_copy = add_copy(
            env.client, stack_key=other_key, repo_id=UUID("0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c")
        )
        held: list[pb.Operation] = []

        def hold_first(op: pb.Operation) -> pb.OperationResult | None:
            if not held:
                held.append(op)
                return None
            return default_answer(op)

        a = FakeAgent(ws, answers={"restore.data": hold_first})
        # The second plan is checked first (its checks need the node's lock too).
        second = plan(
            env,
            [a],
            stack_id=env.stack_id(other_key),
            copy_id=str(other_copy),
            mode="new_volumes",
            target_node_id=node.node_id,
        )
        reds = [c for c in env.restore(second)["checks"] if c["level"] == "red"]
        assert not reds, reds
        first = _start_in_place(env, a, copy_id)
        pump([a], lambda: bool(held))
        yellow = [c["id"] for c in env.restore(second)["checks"] if c["level"] == "yellow"]
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{second}/start",
            json={"accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        # The node is the first restore's: the second waits and sends nothing.
        for _ in range(40):
            a.step(0.05)
        assert env.restore(second)["run_state"] == "waiting"
        assert len(a.of_type("restore.data")) == 1
        send(ws, pb.Frame(operation_result=default_answer(held[0])))
        assert run_to_end(env, [a], first)["run_state"] == "succeeded"
        assert run_to_end(env, [a], second)["run_state"] == "succeeded"
        assert len(a.of_type("restore.data")) == 2
        assert not env.rows(select(ResourceLock))
        passwords = {o.restore_data.repository.password for o in a.of_type("restore.data")}
    for password in passwords:
        _assert_no_leak(env, caplog, password)  # modes 1 and 2


def test_admin_closed_origin_stop_leaves_start_anyway(env: Env) -> None:
    na, nb = two_nodes(env)
    with agent_session(env.agent, na) as (wa, _), agent_session(env.agent, nb) as (wb, _):
        setup_node(env, wa)
        send(wb, pb.Frame(inventory=empty_inventory()))
        copy_id = add_copy(env.client)
        a = FakeAgent(wa, answers={"stack.stop": lambda op: None})  # the stop never answers
        b = FakeAgent(wb, inventory=empty_inventory())
        rid = plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        yellow = [c["id"] for c in env.restore(rid)["checks"] if c["level"] == "yellow"]
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "accept_warnings": yellow},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: bool(a.of_type("stack.stop")))
        stop = UUID(a.of_type("stack.stop")[0].operation_id)
        # The agent's "accepted" frame is handled first: handled after ``to_unknown`` it would
        # revive the child (a sign of life), and the close below would be refused.
        wait_until(
            lambda: env.rows(select(Operation).where(Operation.id == stop))[0].status == "running",
            10,
        )
        runtime = runtime_of(env.client)
        assert runtime.restores is not None
        call(env.client, runtime.restores.to_unknown, [stop], "node_silent")
        # Another restore's id cannot close this child (F12).
        other = env.client.post(
            "/api/v1/restores",
            json={
                "stack_id": env.stack_id(),
                "copy_id": str(copy_id),
                "mode": "new_volumes",
                "target_node_id": na.node_id,
            },
        )
        assert other.status_code == 201, other.text
        other_id = other.json()["restore_id"]
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{other_id}/children/{stop}/close",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 404, r.text
        env.c.advance(seconds=31)
        r = env.client.post(
            f"/api/v1/restores/{rid}/children/{stop}/close",
            json={"name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
        body = run_to_end(env, [a, b], rid)
        assert body["failure_reason"] == "origin_stop_failed", body
        assert body["result"]["stop_unknown"] == str(stop)
        assert ("not_restarted", "stop_outcome_unknown") in env.alerts.events
        closes = [
            e.detail for e in env.rows(select(AuditEntry)) if e.action == "restore.close_child"
        ]
        assert closes == [{"restore": rid, "operation": str(stop)}]
        # "Start anyway" releases the hold that stop may have taken.
        env.c.advance(seconds=31)
        r = _post_while_pumping(
            env, [a, b], f"/api/v1/restores/{rid}/start-anyway", {"name": "example"}
        )
        assert r.status_code == 202, r.text
        pump([a, b], lambda: bool(a.of_type("stack.start")))
        start = a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD and start.hold_operation_id == str(stop)


def test_a_copy_retention_removed_is_gone(env: Env) -> None:
    """Stage 9 keeps forgotten, to-forget and missing copies for a while: a restore never
    starts from one (plan, checks, start and the recheck after the locks)."""
    from ferryway_central.db.models_operations import CopyStatus

    runtime = runtime_of(env.client)
    assert runtime.restores is not None
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")

        def set_status(status: str) -> None:
            async def go() -> None:
                async with runtime.session_factory() as db:
                    copy = await db.get(BackupCopy, copy_id)
                    assert copy is not None
                    copy.status = status
                    await db.commit()

            call(env.client, go)

        for status in (
            CopyStatus.FORGET_PENDING.value,
            CopyStatus.FORGOTTEN.value,
            CopyStatus.MISSING.value,
        ):
            set_status(status)
            r = env.client.post(
                f"/api/v1/restores/{rid}/start",
                json={"name": "example", "skip_safety_copy": True},
                headers=step_up(env.c, env.admin.secret),
            )
            assert r.status_code == 409 and r.json()["code"] == "copy_gone", (status, r.text)
            assert call(env.client, runtime.restores._recheck, UUID(rid)) == "copy_gone"
            r = env.client.post(
                "/api/v1/restores",
                json={"stack_id": env.stack_id(), "copy_id": str(copy_id), "mode": "in_place"},
            )
            assert r.status_code == 404 and r.json()["code"] == "copy_gone", (status, r.text)
        r = env.client.post(f"/api/v1/restores/{rid}/check")
        assert r.status_code == 200, r.text
        pump([a], lambda: env.restore(rid)["state"] == "ready")
        copy_check = next(c for c in env.restore(rid)["checks"] if c["id"] == "copy")
        assert (copy_check["level"], copy_check["key"]) == ("red", "restore.checks.copy_gone")
        assert env.restore(rid)["run_state"] is None
        assert not a.of_type("stack.stop")


# --- destination change (owner decision of 11 Dec) ---------------------------------------------


def _open_change(env: Env, status: str = "running") -> UUID:
    """A destination change of the stack still in progress (its copies are moving)."""
    runtime = runtime_of(env.client)

    async def go() -> UUID:
        async with runtime.session_factory() as db:
            op = Operation(
                type="destination.change",
                stack_id=UUID(env.stack_id()),
                status=status,
                requested_by="test",
                deadline_at=env.c.now + timedelta(days=1),
            )
            db.add(op)
            await db.commit()
            return op.id

    result: UUID = call(env.client, go)
    return result


def test_no_restore_starts_while_the_copies_move(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        change = _open_change(env)
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 409 and r.json()["code"] == "destination_change_running", r.text
        assert env.restore(rid)["state"] == "ready"
        assert not a.of_type("stack.stop")

        async def close() -> None:
            async with runtime_of(env.client).session_factory() as db:
                op = await db.get(Operation, change)
                assert op is not None
                op.status = "succeeded"
                await db.commit()

        call(env.client, close)
        env.c.advance(seconds=31)  # a new step-up code
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        assert run_to_end(env, [a], rid)["run_state"] == "succeeded"


def test_a_started_restore_whose_copy_moved_stops_before_the_stack(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        copy_id = add_copy(env.client)
        a = FakeAgent(ws)
        rid = plan(env, [a], stack_id=env.stack_id(), copy_id=str(copy_id), mode="in_place")
        # The parent waits for the node: the start raced a move whose switch then re-pointed
        # the copy to new snapshots.
        blocker = _hold_node(env, UUID(node.node_id))
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        for _ in range(10):
            a.step(0.05)

        async def repoint() -> None:
            async with runtime_of(env.client).session_factory() as db:
                copy = await db.get(BackupCopy, copy_id)
                assert copy is not None
                copy.data_snapshot_id = "e" * 64
                await db.commit()

        call(env.client, repoint)
        _release_node(env, blocker)
        body = run_to_end(env, [a], rid)
        assert body["run_state"] == "failed" and body["failure_reason"] == "preflight_stale", body
        assert not a.of_type("stack.stop") and not a.of_type("restore.data")


def test_the_projects_own_network_goes_without_the_subnet_docker_chose() -> None:
    """Docker's choice on the old node is often another network's on the new one: asked for
    again, the network is refused ("pool overlaps") and the restore fails."""
    from ferryway_central.restores import plan as rplan

    def spec(subnet: str, *, project: str = "example", fixed: str = "") -> list[str]:
        ends = {"IPAMConfig": {"IPv4Address": fixed} if fixed else None}
        desc = {
            "containers": [
                {
                    "Config": {"Labels": {"com.docker.compose.project": "example"}},
                    "NetworkSettings": {"Networks": {"example_default": ends}},
                }
            ],
            "networks": [
                {
                    "Name": "example_default",
                    "Driver": "bridge",
                    "Labels": {"com.docker.compose.project": project},
                    "IPAM": {"Driver": "default", "Config": [{"Subnet": subnet}]},
                }
            ],
        }
        return [p["subnet"] for p in rplan.network_spec(desc, "example_default")["ipam"]]

    assert spec("172.23.0.0/16") == [] and spec("192.168.48.0/20") == []
    assert spec("172.23.0.0/16", fixed="172.23.0.10") == ["172.23.0.0/16"]
    assert spec("10.20.30.0/24") == ["10.20.30.0/24"]
    assert spec("172.23.4.0/24") == ["172.23.4.0/24"]
    assert spec("172.23.0.0/16", project="another") == ["172.23.0.0/16"], "an external network"
