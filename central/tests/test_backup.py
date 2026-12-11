"""Backup operations (stage 6, central side) with a fake agent over the channel: queue,
preparation, delivery, results, copies and the metadata snapshot, locks, unknown outcomes and
Resync, rejections, cancel and close, error table of the specification, roles."""

import logging
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.testclient import WebSocketTestSession

from ferryway_central.backup.storage import StorageError
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Operation
from ferryway_central.db.models_grants import DataGrant
from ferryway_central.db.models_operations import BackupCopy, ResourceLock
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.security.keys import parse_master_key, repository_password
from tests import inventory_fixtures as fx
from tests.agents import EnrolledNode, add_node, agent_client, send, wait_until
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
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
from tests.stage4 import answer_reads
from tests.stage6 import (
    DEST_ID,
    META,
    READS,
    REPO_ID,
    SNAP_1,
    SNAP_2,
    FakeStorage,
    RecordingAlerts,
    agent_session,
    backup_result,
    call,
    expect_body,
    log_lines,
    manifest_of,
    runtime_of,
    serve_until_backup,
)

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


class Env:
    def __init__(
        self,
        client: TestClient,
        agent: TestClient,
        admin: Admin,
        c: Clock,
        storage: FakeStorage,
        alerts: RecordingAlerts,
    ) -> None:
        self.client, self.agent, self.admin, self.c = client, agent, admin, c
        self.storage, self.alerts = storage, alerts
        self.node: EnrolledNode | None = None
        self.stacks: dict[str, dict[str, Any]] = {}

    def rows(self, statement: Any) -> list[Any]:
        with session_of(self.client) as db:
            return db(statement)

    def op(self, op_id: str) -> dict[str, Any]:
        r = self.client.get(f"/api/v1/operations/{op_id}")
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    def wait_state(self, op_id: str, state: str, timeout: float = 5.0) -> dict[str, Any]:
        body: dict[str, Any] = {}

        def done() -> bool:
            nonlocal body
            body = self.op(op_id)
            return bool(body["state"] == state)

        wait_until(done, timeout)
        return body

    def start(self, key: str = "compose:example") -> dict[str, Any]:
        r = self.client.post(f"/api/v1/stacks/{self.stacks[key]['id']}/backup")
        assert r.status_code == 202, r.text
        body: dict[str, Any] = r.json()
        return body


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
        storage, alerts = FakeStorage(), RecordingAlerts()
        runtime.backup_storage = storage
        runtime.backup_alerts = alerts
        with agent_client(client) as agent:
            yield Env(client, agent, admin, c, storage, alerts)


def setup_node(env: Env, ws: WebSocketTestSession) -> None:
    send(ws, pb.Frame(inventory=fx.default_inventory()))
    answer_reads(ws, READS)

    def ready() -> bool:
        r = env.client.get("/api/v1/stacks")
        env.stacks = {s["key"]: s for s in r.json()}
        return len(env.stacks) == 2 and all(s["definition_read_at"] for s in env.stacks.values())

    wait_until(ready)


@pytest.fixture
def node(env: Env) -> EnrolledNode:
    env.node = add_node(env.client, env.agent, env.c, env.admin)
    return env.node


def accept(ws: WebSocketTestSession, op: pb.Operation) -> None:
    send(ws, pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op.operation_id)))


def password(env: Env) -> str:
    return repository_password(parse_master_key(env.admin.master_key), REPO_ID)


def test_backup_end_to_end(env: Env, node: EnrolledNode) -> None:
    client = env.client
    with agent_session(env.agent, node) as (ws, welcome):
        assert dict(welcome.log_acks) == {}
        setup_node(env, ws)
        started = env.start()
        op_id = started["operation_id"]
        op = serve_until_backup(ws)
        assert op.operation_id == op_id
        p = op.backup
        assert p.stack_key == "compose:example"
        assert p.stack_id == env.stacks["compose:example"]["id"]
        assert list(p.volumes) == ["example_pgdata"]  # the NFS volume is never copied
        assert list(p.binds) == ["/srv/example/app/data"]  # the docker socket is a system path
        assert sorted(p.containers) == ["example-app-1", "example-db-1"]
        assert p.repository_url == f"https://central.example.test:8443/repo/{DEST_ID}/{REPO_ID}/"
        assert p.repository_password == password(env)
        assert p.parent_snapshot_id == ""
        assert p.downtime_limit_s == 1800 and p.health_timeout_s == 300
        now_ms = int(env.c.now.timestamp() * 1000)
        assert op.deadline_unix_ms == now_ms + 5 * 60 * 1000
        assert env.storage.ensured == [REPO_ID]

        body = env.op(op_id)
        assert body["state"] == "sent" and body["can_cancel"] is True
        locks = env.rows(select(ResourceLock))
        assert {(lk.resource_type, lk.mode) for lk in locks} == {
            ("node", "exclusive"),
            ("repository", "shared"),
        }
        grant = env.rows(select(DataGrant))[0]
        assert grant.mode == "write" and grant.ended_at is None
        # The grant outlives the delivery deadline, the preflight and the downtime limit.
        assert grant.expires_at >= env.c.now + timedelta(minutes=5 + 2 + 30)

        accept(ws, op)
        env.wait_state(op_id, "running")
        send(
            ws,
            pb.Frame(
                backup_step_event=pb.BackupStepEvent(
                    operation_id=op_id, step="stop", state="running", detail="stopping 2"
                )
            ),
        )
        send(
            ws,
            pb.Frame(
                progress=pb.Progress(
                    operation_id=op_id, step="copy", percent=40, bytes_done=80, total_bytes=200
                )
            ),
        )
        send(ws, log_lines(op_id, 1, 3))
        ack = expect_body(ws, "log_ack").log_ack
        assert (ack.operation_id, ack.seq) == (op_id, 3)
        send(ws, log_lines(op_id, 2, 3))  # 2-3 again and 4
        assert expect_body(ws, "log_ack").log_ack.seq == 4
        send(ws, log_lines(op_id, 6, 1))  # a gap: not stored, ack stays
        assert expect_body(ws, "log_ack").log_ack.seq == 4

        def progressing() -> bool:
            b = env.op(op_id)
            steps = {s["name"]: s for s in b["steps"]}
            return b["progress"] is not None and steps["stop"]["state"] == "running"

        wait_until(progressing)
        assert env.op(op_id)["progress"]["bytes_done"] == 80

        r = client.get(f"/api/v1/operations/{op_id}/logs", params={"after_seq": 1})
        assert [line["seq"] for line in r.json()["lines"]] == [2, 3, 4]
        assert r.json()["last_seq"] == 4 and r.json()["finished"] is False

        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        assert expect_body(ws, "backup_result_ack").backup_result_ack.operation_id == op_id
        body = env.wait_state(op_id, "succeeded")
        assert body["failure_reason"] is None and body["downtime_ms"] == 25_000
        assert body["copy"]["data_snapshot_id"] == SNAP_1
        assert {s["name"]: s["state"] for s in body["steps"]}["health"] == "done"

        def meta_done() -> bool:
            b = env.op(op_id)
            closed = {s["name"]: s["state"] for s in b["steps"]}["close"] == "done"
            return bool(b["copy"]["status"] == "ok" and closed)

        wait_until(meta_done)
        body = env.op(op_id)
        assert {s["name"]: s["state"] for s in body["steps"]} == {
            "prepare": "done",
            "stop": "done",
            "copy": "done",
            "start": "done",
            "health": "done",
            "metadata": "done",
            "close": "done",
        }
        assert body["copy"]["meta_snapshot_id"] == META
        assert env.rows(select(ResourceLock)) == []
        assert env.rows(select(DataGrant))[0].end_reason == "finished"

        # The metadata snapshot: same host and op tag, kind meta, tree with manifest,
        # definition and Docker description; the tree is removed afterwards.
        backups = [c for c in env.storage.restic_.calls if c[0] == "backup"]
        assert backups[0][1]["host"] == node.node_id
        assert backups[0][1]["tags"] == [
            f"fw-stack={env.stacks['compose:example']['id']}",
            f"fw-op={op_id}",
            "fw-kind=meta",
        ]
        tree = env.storage.restic_.trees[0]
        assert "docker-description.json" in tree
        assert any(k.startswith("definition/compose/") for k in tree)
        manifest = manifest_of(tree)
        assert manifest["data_snapshot_id"] == SNAP_1
        assert manifest["operation_id"] == op_id
        items = {i["name"]: i for i in manifest["items"]}
        vol = items["example_pgdata"]
        assert (vol["regular_files"], vol["regular_file_bytes"]) == (2, 200)
        assert (vol["dirs"], vol["symlinks"], vol["other_nodes"]) == (1, 1, 1)
        assert items["/srv/example/app/data"]["regular_files"] == 1
        assert items["example_nfs"]["recreate_only"] is True
        assert list((Path(runtime_of(client).settings.metadata_dir)).iterdir()) == []

        copies = client.get(f"/api/v1/stacks/{env.stacks['compose:example']['id']}/copies").json()
        assert len(copies) == 1 and copies[0]["kind"] == "manual" and copies[0]["status"] == "ok"
        assert copies[0]["downtime_ms"] == 25_000 and copies[0]["size_bytes"] == 207
        history = client.get(
            f"/api/v1/stacks/{env.stacks['compose:example']['id']}/downtime"
        ).json()
        assert history[0]["downtime_ms"] == 25_000

        # Second copy: the parent is the first data snapshot.
        op2_id = env.start()["operation_id"]
        op2 = serve_until_backup(ws)
        assert op2.operation_id == op2_id and op2.backup.parent_snapshot_id == SNAP_1
        accept(ws, op2)
        send(ws, pb.Frame(operation_result=backup_result(op2_id, snapshot=SNAP_2)))
        env.wait_state(op2_id, "succeeded")
        params = {"state": "succeeded", "type": "backup"}
        listed = client.get("/api/v1/operations", params=params).json()
        assert [i["id"] for i in listed["items"]] == [op2_id, op_id]

    audit = {e.action for e in env.rows(select(AuditEntry))}
    assert {"backup.request", "backup.finish"} <= audit
    assert env.alerts.events == []


def test_one_backup_per_node_queue(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        first = env.start("compose:example")
        op1 = serve_until_backup(ws)
        second = env.start("container:tool-example")
        assert second["queued"] is True
        assert env.op(second["operation_id"])["state"] == "waiting"
        # A second request for the same stack is refused while the first is open.
        r = env.client.post(f"/api/v1/stacks/{env.stacks['compose:example']['id']}/backup")
        assert r.status_code == 409 and r.json()["code"] == "backup_already_queued"
        accept(ws, op1)
        env.wait_state(first["operation_id"], "running")
        assert env.op(second["operation_id"])["state"] == "waiting"
        send(ws, pb.Frame(operation_result=backup_result(op1.operation_id)))
        op2 = serve_until_backup(ws)
        assert op2.operation_id == second["operation_id"]
        assert op2.backup.stack_key == "container:tool-example"
        assert list(op2.backup.volumes) == ["tool-data"]


def test_unknown_outcome_then_resync(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        accept(ws, op)
        env.wait_state(op_id, "running")
        send(ws, log_lines(op_id, 1, 5))
        assert expect_body(ws, "log_ack").log_ack.seq == 5
    body = env.wait_state(op_id, "unknown")
    assert body["can_close"] is True and body["finished_at"] is None
    assert len(env.rows(select(ResourceLock))) == 2  # locks kept while unknown
    # Never a replacement while the outcome is unknown.
    r = env.client.post(f"/api/v1/stacks/{env.stacks['compose:example']['id']}/backup")
    assert r.status_code == 409 and r.json()["code"] == "outcome_unknown"

    result = backup_result(op_id)
    entry = pb.JournalEntry(
        operation_id=op_id,
        state="finished",
        type="backup",
        outcome=result.outcome,
        backup=result.backup,
    )
    with agent_session(env.agent, node, entry) as (ws, welcome):
        assert dict(welcome.log_acks) == {op_id: 5}
        body = env.wait_state(op_id, "succeeded")
        assert body["copy"]["data_snapshot_id"] == SNAP_1
        # The resent result is acknowledged and changes nothing.
        send(ws, pb.Frame(operation_result=result))
        assert expect_body(ws, "backup_result_ack").backup_result_ack.operation_id == op_id
    assert len(env.rows(select(BackupCopy))) == 1


def test_never_accepted_operation_is_sent_again(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        serve_until_backup(ws)
    env.wait_state(op_id, "unknown")
    with agent_session(env.agent, node) as (ws, _):  # empty journal: never received
        again = serve_until_backup(ws)
        assert again.operation_id == op_id
        accept(ws, again)
        env.wait_state(op_id, "running")


def test_running_entry_in_resync_and_pending_cancel(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
    env.wait_state(op_id, "unknown")
    r = env.client.post(f"/api/v1/operations/{op_id}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "unknown"
    entry = pb.JournalEntry(operation_id=op_id, state="running", type="backup")
    with agent_session(env.agent, node, entry) as (ws, _):
        cancel = expect_body(ws, "cancel").cancel
        assert cancel.operation_id == op_id
        env.wait_state(op_id, "running")
        send(
            ws,
            pb.Frame(
                operation_result=backup_result(
                    op_id,
                    outcome=pb.OPERATION_OUTCOME_CANCELLED,
                    failure=pb.BACKUP_FAILURE_CANCELLED,
                    snapshot="",
                )
            ),
        )
        body = env.wait_state(op_id, "cancelled")
        assert body["copy"] is None


def test_rejections(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        send(
            ws,
            pb.Frame(
                operation_rejected=pb.OperationRejected(
                    operation_id=op_id, reason=pb.REJECT_REASON_BUSY
                )
            ),
        )
        env.wait_state(op_id, "waiting")
        assert env.rows(select(ResourceLock)) == []
        env.c.advance(seconds=31)

        async def kick() -> None:
            assert runtime.backups is not None and env.node is not None
            runtime.backups.kick(UUID(env.node.node_id))

        call(env.client, kick)
        op = serve_until_backup(ws)
        assert op.operation_id == op_id  # same id again
        send(
            ws,
            pb.Frame(
                operation_rejected=pb.OperationRejected(
                    operation_id=op_id, reason=pb.REJECT_REASON_DUPLICATE
                )
            ),
        )
        env.wait_state(op_id, "unknown")
        # The journal answers: it ran and failed before the stop.
        send(
            ws,
            pb.Frame(
                operation_result=backup_result(
                    op_id,
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    failure=pb.BACKUP_FAILURE_PREFLIGHT_PASSWORD,
                    snapshot="",
                    touched=False,
                )
            ),
        )
        body = env.wait_state(op_id, "failed")
        assert body["failure_reason"] == "preflight_password"
        assert env.alerts.events == [("failed", "preflight_password")]

        op2_id = env.start()["operation_id"]
        serve_until_backup(ws)
        send(
            ws,
            pb.Frame(
                operation_rejected=pb.OperationRejected(
                    operation_id=op2_id, reason=pb.REJECT_REASON_INVALID, detail="invalid stack key"
                )
            ),
        )
        body = env.wait_state(op2_id, "failed")
        assert body["failure_reason"] == "invalid"
        assert env.rows(select(ResourceLock)) == []


def test_destination_unreachable_fails_before_stop(env: Env, node: EnrolledNode) -> None:
    env.storage.fail = StorageError(
        "the destination does not answer", code="destination_unreachable"
    )
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        with pytest.raises(TimeoutError):  # reads answered, no backup sent
            serve_until_backup(ws, timeout=0.5)
        body = env.wait_state(op_id, "failed")
        assert body["failure_reason"] == "destination_unreachable"
        assert body["result"]["stack_touched"] is False
        steps = {s["name"]: s["state"] for s in body["steps"]}
        assert steps["prepare"] == "failed" and steps["stop"] == "skipped"
        assert env.alerts.events == [("failed", "destination_unreachable")]
        assert env.rows(select(ResourceLock)) == []


def test_no_destination_by_default(env: Env, node: EnrolledNode) -> None:
    from ferryway_central.backup.storage import UnavailableStorage

    runtime_of(env.client).backup_storage = UnavailableStorage()
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        body = env.wait_state(op_id, "failed")
        assert body["failure_reason"] == "no_destination"
        assert "destination" in body["detail"]


@pytest.mark.parametrize("case", ["unhealthy", "incomplete"])
def test_result_cases(env: Env, node: EnrolledNode, case: str) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        if case == "unhealthy":
            result = backup_result(
                op_id,
                outcome=pb.OPERATION_OUTCOME_FAILED,
                failure=pb.BACKUP_FAILURE_RESTART_UNHEALTHY,
                healthy=False,
            )
        else:
            result = backup_result(op_id, complete=False, unreadable=2)
        send(ws, pb.Frame(operation_result=result))
        expect_body(ws, "backup_result_ack")
        if case == "unhealthy":
            body = env.wait_state(op_id, "failed")
            assert body["failure_reason"] == "restart_unhealthy"
            # The copy stays valid; the most severe alert is raised.
            assert body["copy"]["data_snapshot_id"] == SNAP_1
            assert ("not_restarted", ["example-db-1"]) in env.alerts.events
            assert ("failed", "restart_unhealthy") in env.alerts.events
        else:
            body = env.wait_state(op_id, "succeeded")
            assert body["warnings"] == 1 and body["copy"]["complete"] is False
            assert body["result"]["unreadable_count"] == 2
            assert env.alerts.events == [("incomplete", 2)]


def test_stale_lock_removed_and_retried_once(env: Env, node: EnrolledNode) -> None:
    locked = {
        "outcome": pb.OPERATION_OUTCOME_FAILED,
        "failure": pb.BACKUP_FAILURE_PREFLIGHT_LOCKED,
        "snapshot": "",
        "touched": False,
    }
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id, **locked)))
        retry = serve_until_backup(ws)
        assert retry.operation_id != op_id
        assert [c for c in env.storage.restic_.calls if c[0] == "unlock"] == [("unlock", None)]
        body = env.op(retry.operation_id)
        assert body["retry_of"] == op_id
        assert "stale lock" in env.op(op_id)["detail"]
        assert env.alerts.events == []
        accept(ws, retry)
        send(ws, pb.Frame(operation_result=backup_result(retry.operation_id, **locked)))
        env.wait_state(retry.operation_id, "failed")
        wait_until(lambda: env.alerts.events == [("failed", "preflight_locked")])
        assert len([c for c in env.storage.restic_.calls if c[0] == "unlock"]) == 1


def test_cancel_waiting_and_running(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        first = env.start("compose:example")["operation_id"]
        op1 = serve_until_backup(ws)
        second = env.start("container:tool-example")["operation_id"]
        r = env.client.post(f"/api/v1/operations/{second}/cancel")
        assert r.status_code == 200 and r.json()["state"] == "cancelled"
        accept(ws, op1)
        env.wait_state(first, "running")
        r = env.client.post(f"/api/v1/operations/{first}/cancel")
        assert r.status_code == 200 and r.json()["state"] == "running"
        assert expect_body(ws, "cancel").cancel.operation_id == first
        assert env.op(first)["cancel_requested"] is True
        r = env.client.post(f"/api/v1/operations/{second}/cancel")
        assert r.status_code == 409 and r.json()["code"] == "finished"


def test_close_unknown_and_late_result(env: Env, node: EnrolledNode) -> None:
    client, c, admin = env.client, env.c, env.admin
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
    env.wait_state(op_id, "unknown")
    # The orphan scan leaves an operation whose outcome is unknown alone.
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    env.storage.restic_.snapshots_result = [
        {"id": SNAP_1, "tags": [f"fw-op={op_id}", "fw-kind=data"]}
    ]
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert env.op(op_id)["copy"] is None
    url = f"/api/v1/operations/{op_id}/close"
    r = client.post(url, json={"name": "example"})
    assert r.status_code == 403  # step-up required
    r = client.post(url, json={"name": "wrong"}, headers=step_up(c, admin.secret))
    assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
    r = client.post(url, json={"name": "example"}, headers=step_up(c, admin.secret))
    assert r.status_code == 200, r.text
    body = env.op(op_id)
    assert body["state"] == "failed" and body["failure_reason"] == "closed_by_admin"
    assert env.rows(select(ResourceLock)) == []
    assert env.rows(select(DataGrant))[0].end_reason == "revoked"
    # Once closed, the scan records the copy; the late result then reuses it.
    assert call(env.client, runtime.backups.scan_orphans) == 1
    # A late result changes nothing but is recorded, and its copy is kept.
    result = backup_result(op_id)
    entry = pb.JournalEntry(
        operation_id=op_id, state="finished", type="backup", outcome=result.outcome
    )
    with agent_session(env.agent, node, entry) as (ws, _):
        send(ws, pb.Frame(operation_result=result))
        expect_body(ws, "backup_result_ack")
        wait_until(lambda: env.op(op_id)["copy"] is not None)
        assert env.op(op_id)["state"] == "failed"
    assert "backup.late_result" in {e.action for e in env.rows(select(AuditEntry))}
    assert len(env.rows(select(BackupCopy))) == 1
    assert "operation.close" in {e.action for e in env.rows(select(AuditEntry))}


def test_unknown_alert_after_one_hour(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
    env.wait_state(op_id, "unknown")
    assert runtime.backups is not None
    call(env.client, runtime.backups.sweep)
    assert env.alerts.events == []
    env.c.advance(minutes=61)
    call(env.client, runtime.backups.sweep)
    call(env.client, runtime.backups.sweep)
    assert env.alerts.events == [("unknown", op_id)]


def test_silent_node_and_central_restart(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
        env.c.advance(seconds=91)  # no frame for 90 s
        call(env.client, runtime.backups.sweep)
        assert env.op(op_id)["state"] == "unknown"
        send(ws, pb.Frame(progress=pb.Progress(operation_id=op_id, step="copy", percent=50)))
        env.wait_state(op_id, "running")  # the node speaks again
        call(env.client, runtime.backups.recover)  # as at a central restart
        body = env.op(op_id)
        assert body["state"] == "unknown" and body["detail"] == "central_restarted"
        assert len(env.rows(select(ResourceLock))) == 2


def test_metadata_retry(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    env.storage.restic_.fail_backup = "repository unreachable"
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")

        def failed_meta() -> bool:
            steps = {s["name"]: s for s in env.op(op_id)["steps"]}
            return bool(steps["metadata"]["state"] == "failed")

        wait_until(failed_meta)
        assert env.op(op_id)["copy"]["status"] == "meta_pending"
        assert env.rows(select(ResourceLock)) == []
        env.storage.restic_.fail_backup = None
        assert call(env.client, runtime.backups.retry_metadata) == 1
        assert env.op(op_id)["copy"]["status"] == "ok"
        # An existing metadata snapshot is adopted, never written twice.
        env.storage.restic_.snapshots_result = [
            {"id": "f" * 64, "tags": [f"fw-op={op_id}", "fw-kind=meta"]}
        ]
        assert call(env.client, runtime.backups.retry_metadata) == 0


def test_orphan_scan(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
    env.storage.restic_.snapshots_result = [
        {"id": SNAP_1, "tags": [f"fw-op={op_id}", "fw-kind=data"]},
        {"id": "9" * 64, "tags": ["fw-op=not-ours", "fw-kind=data"]},
    ]
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert ("unknown_copy", "9" * 64) in env.alerts.events
    # One alert per foreign snapshot, not one per pass.
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert env.alerts.events.count(("unknown_copy", "9" * 64)) == 1


def test_orphan_scan_completes_a_first_copy_without_snapshot_id(
    env: Env, node: EnrolledNode
) -> None:
    """Agent-restart recovery: restic ended while the agent was down, so the result has no
    snapshot id (warning ``copy_outcome_unknown``) and the stack has no copy yet; the scan
    still looks in the operation's repository and completes the copy from the tagged
    snapshot."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        result = backup_result(op_id, snapshot="", complete=False, unreadable=2)
        result.backup.warnings.append("copy_outcome_unknown")
        send(ws, pb.Frame(operation_result=result))
        env.wait_state(op_id, "succeeded")
        assert env.op(op_id)["copy"] is None
        env.storage.restic_.snapshots_result = [
            {
                "id": SNAP_1,
                "time": "2026-12-10T10:00:02Z",
                "tags": [f"fw-op={op_id}", "fw-kind=data"],
                "summary": {"total_bytes_processed": 207, "data_added": 180},
            }
        ]
        assert call(env.client, runtime.backups.scan_orphans) == 1
        assert call(env.client, runtime.backups.scan_orphans) == 0

        def copied() -> bool:
            copy = env.op(op_id)["copy"]
            return bool(copy and copy["data_snapshot_id"] == SNAP_1)

        wait_until(copied)
        copy = env.rows(select(BackupCopy))[0]
        assert copy.complete is False and copy.unreadable_count == 2


def test_roles_and_estimate(env: Env, node: EnrolledNode) -> None:
    client, c, admin = env.client, env.c, env.admin
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        stack_id = env.stacks["compose:example"]["id"]
        r = client.get(f"/api/v1/stacks/{stack_id}/estimate")
        body = r.json()
        assert body["first_copy"] is True and body["throughput_source"] == "default"
        assert body["covered_bytes"] == 20_000_000 * 1800 and body["included_bytes"] is None
        r = client.put(
            f"/api/v1/stacks/{stack_id}/backup-settings",
            json={"max_downtime_minutes": 90, "health_timeout_minutes": 10},
        )
        assert r.status_code == 200
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        assert op.backup.downtime_limit_s == 5400 and op.backup.health_timeout_s == 600
        accept(ws, op)
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        body = client.get(f"/api/v1/stacks/{stack_id}/estimate").json()
        assert body["first_copy"] is False and body["throughput_source"] == "observed"

        r = client.post(
            "/api/v1/users",
            json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 201, r.text
        with other_client(client, headers={"X-Requested-With": "ferryway"}) as obs:
            secret, _ = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
            assert obs.get("/api/v1/operations").status_code == 200
            assert obs.get(f"/api/v1/operations/{op_id}").status_code == 200
            assert obs.get(f"/api/v1/operations/{op_id}/logs").status_code == 200
            assert obs.get(f"/api/v1/stacks/{stack_id}/copies").status_code == 200
            assert obs.post(f"/api/v1/stacks/{stack_id}/backup").status_code == 403
            assert obs.post(f"/api/v1/operations/{op_id}/cancel").status_code == 403
            r = obs.post(
                f"/api/v1/operations/{op_id}/close",
                json={"name": "example"},
                headers=step_up(c, secret),
            )
            assert r.status_code == 403
            r = obs.put(
                f"/api/v1/stacks/{stack_id}/backup-settings",
                json={"max_downtime_minutes": 5, "health_timeout_minutes": 5},
            )
            assert r.status_code == 403


def test_no_secret_in_logs_and_api(
    env: Env, node: EnrolledNode, caplog: pytest.LogCaptureFixture
) -> None:
    client = env.client
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        secret = op.backup.repository_password
        accept(ws, op)
        line = pb.LogLines(
            operation_id=op_id,
            lines=[
                pb.LogLine(seq=1, level=pb.LOG_LEVEL_ERROR, text=f"oops RESTIC_PASSWORD={secret}"),
                pb.LogLine(seq=2, level=pb.LOG_LEVEL_INFO, text="copy started"),
            ],
        )
        send(ws, pb.Frame(log_lines=line))
        assert expect_body(ws, "log_ack").log_ack.seq == 2
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        texts = [
            client.get(f"/api/v1/operations/{op_id}").text,
            client.get(f"/api/v1/operations/{op_id}/logs").text,
            client.get("/api/v1/operations").text,
            client.get(f"/api/v1/stacks/{env.stacks['compose:example']['id']}/copies").text,
            client.get("/api/v1/audit").text,
        ]
        lines = client.get(f"/api/v1/operations/{op_id}/logs").json()["lines"]
        assert lines[0]["text"].startswith("[line withheld")
        logged = "\n".join(r.getMessage() for r in caplog.records)
        for text in [*texts, logged]:
            assert secret not in text
        stored = env.rows(select(Operation).where(Operation.id == UUID(op_id)))[0]
        assert secret not in str(stored.params) and secret not in str(stored.result)


def test_purge_keeps_copies(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, log_lines(op_id, 1, 2))
        expect_body(ws, "log_ack")
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
    assert call(env.client, runtime.backups.purge) == 0
    env.c.advance(days=181)
    assert call(env.client, runtime.backups.purge) == 1
    assert env.rows(select(Operation).where(Operation.id == UUID(op_id))) == []
    copies = env.rows(select(BackupCopy))
    assert len(copies) == 1 and copies[0].operation_id is None
