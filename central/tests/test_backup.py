"""Backup operations (stage 6, central side) with a fake agent over the channel: queue,
preparation, delivery, results, copies and the metadata snapshot, locks, unknown outcomes and
Resync, rejections, cancel and close, error table of the specification, roles."""

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.testclient import WebSocketTestSession

from ferryway_central.backup.storage import StorageError
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Operation, TotpCredential
from ferryway_central.db.models_destinations import DataGrant, Repository
from ferryway_central.db.models_operations import BackupCopy, ResourceLock
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.security.keys import parse_master_key, repository_password
from tests import inventory_fixtures as fx
from tests.agents import EnrolledNode, add_node, agent_client, send, wait_until
from tests.conftest import PG_URL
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
    EMPTY,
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
        storage, alerts = FakeStorage(runtime=runtime), RecordingAlerts()
        runtime.backup_storage = storage
        runtime.backup_alerts = alerts
        call(client, _no_startup_round, runtime, c)
        with agent_client(client) as agent:
            yield Env(client, agent, admin, c, storage, alerts)


async def _no_startup_round(runtime: Any, c: Clock) -> None:
    """The first sweep, 5 s after the start, runs a metadata round and an orphan scan of its own.
    On a loaded machine it lands in the middle of a test and counts one more attempt, scan or
    copy. A round already started ends here; the next one waits for the clock to move 10
    minutes (or for ``recover``), as the tests that call ``_meta_round`` themselves expect."""
    assert runtime.backups is not None
    runtime.backups._last_meta_retry = c()
    await runtime.backups.idle()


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


def data_snap(env: Env, op_id: str, snap: str = SNAP_1, **extra: Any) -> dict[str, Any]:
    """``restic snapshots --json`` entry of a data snapshot as the agent writes it."""
    assert env.node is not None
    stack_id = env.stacks["compose:example"]["id"]
    return {
        "id": snap,
        "hostname": env.node.node_id,
        "tags": [f"fw-stack={stack_id}", f"fw-op={op_id}", "fw-kind=data"],
        **extra,
    }


SNAP_HOT = "7" * 64


def hot_result(op_id: str, size: int = 5000, seconds: float = 1.0, **kw: Any) -> Any:
    """A result with the first pass, done with the stack running."""
    result = backup_result(op_id, **kw)
    result.backup.hot_snapshot_id = SNAP_HOT
    result.backup.hot_summary.total_bytes_processed = size
    result.backup.hot_summary.total_duration_s = seconds
    result.backup.hot_summary.data_added = 4000
    return result


def hot_snap(env: Env, op_id: str, **extra: Any) -> dict[str, Any]:
    snap = data_snap(env, op_id, SNAP_HOT, **extra)
    return {**snap, "tags": [*snap["tags"][:2], "fw-kind=hot"]}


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
        assert p.hot_limit_s == 24 * 3600 and p.full_check is False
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
        # The grant outlives the delivery deadline, the preflight, the first pass (stack
        # running, up to a day) and the downtime limit.
        assert grant.expires_at >= env.c.now + timedelta(hours=24, minutes=5 + 2 + 30)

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
            "hot": "skipped",  # an agent of before the two passes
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
        # The whole bundle, where the stage 10 restore reads it.
        bundle = json.loads(tree["definition/bundle.json"])
        assert bundle["compose"]["files"] and "docker" in bundle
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
        # Started by hand on the stack's page: left out, or asked for alone.
        by_hand = client.get("/api/v1/operations", params={**params, "manual": True}).json()
        assert [i["id"] for i in by_hand["items"]] == [op2_id, op_id]
        others = client.get("/api/v1/operations", params={"manual": False}).json()["items"]
        assert not {op_id, op2_id} & {i["id"] for i in others}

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
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        serve_until_backup(ws)
    env.wait_state(op_id, "unknown")
    with agent_session(env.agent, node) as (ws, _):  # empty journal
        # The agent may still be admitting it (Docker scan before the journal entry): kept
        # unknown, with its locks, until the admission window has passed.
        with pytest.raises(TimeoutError):
            expect_body(ws, "operation", timeout=0.5)
        body = env.op(op_id)
        assert body["state"] == "unknown"
        assert len(env.rows(select(ResourceLock))) == 2
        call(env.client, runtime.backups.sweep)
        assert env.op(op_id)["state"] == "unknown"
        env.c.advance(minutes=5, seconds=150)  # past the old 90 s window: still admitting
        call(env.client, runtime.backups.sweep)
        assert env.op(op_id)["state"] == "unknown"
        env.c.advance(seconds=31)  # delivery deadline + admission window
        call(env.client, runtime.backups.sweep)
        again = serve_until_backup(ws)
        assert again.operation_id == op_id
        accept(ws, again)
        env.wait_state(op_id, "running")


def test_late_reconnect_resends_at_once(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        serve_until_backup(ws)
    env.wait_state(op_id, "unknown")
    env.c.advance(minutes=8, seconds=1)  # past delivery deadline + admission window
    with agent_session(env.agent, node) as (ws, _):  # empty journal: never received
        again = serve_until_backup(ws)
        assert again.operation_id == op_id


def test_frames_revive_an_operation_admitted_during_a_reconnect(
    env: Env, node: EnrolledNode
) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        serve_until_backup(ws)
    env.wait_state(op_id, "unknown")
    r = env.client.post(f"/api/v1/operations/{op_id}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "unknown"
    with agent_session(env.agent, node) as (ws, _):  # admitted after the Resync was sent
        # OperationAccepted went out on the old connection; a step event proves it runs.
        send(
            ws,
            pb.Frame(
                backup_step_event=pb.BackupStepEvent(
                    operation_id=op_id, step="prepare", state="running"
                )
            ),
        )
        body = env.wait_state(op_id, "running")
        assert body["started_at"] is not None
        assert expect_body(ws, "cancel").cancel.operation_id == op_id
        env.c.advance(minutes=10)
        call(env.client, runtime_of(env.client).backups.sweep)  # type: ignore[union-attr]
        assert env.op(op_id)["state"] != "waiting"  # never requeued once it ran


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
        # In the agent's journal: never sent again, even after the admission window.
        env.c.advance(minutes=9)
        call(env.client, runtime.backups.sweep)  # type: ignore[union-attr]
        assert env.op(op_id)["state"] == "unknown"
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
        # Reads answered, no backup sent (a fixed 0.5 s window missed the definition read on
        # a loaded machine).
        body = serve_reads_until(env, ws, op_id, "failed")
        assert body["failure_reason"] == "destination_unreachable"
        assert body["result"]["stack_touched"] is False
        steps = {s["name"]: s["state"] for s in body["steps"]}
        assert steps["prepare"] == "failed" and steps["stop"] == "skipped"
        assert env.alerts.events == [("failed", "destination_unreachable")]
        assert env.rows(select(ResourceLock)) == []


def exclude_all_data(env: Env, key: str) -> None:
    """Exclude every choosable volume and bind folder of a stack."""
    stack = env.client.get(f"/api/v1/stacks/{env.stacks[key]['id']}").json()
    for comp in stack["components"]:
        if comp["kind"] in ("volume", "bind") and comp["choosable"]:
            r = env.client.patch(
                f"/api/v1/stacks/{stack['id']}/components/{comp['id']}", json={"included": False}
            )
            assert r.status_code == 200, r.text


def serve_reads_until(env: Env, ws: WebSocketTestSession, op_id: str, state: str) -> dict[str, Any]:
    """Answer the preparation reads until the operation reaches ``state``; no backup operation
    may reach the node (a definition-only copy is written by the central)."""
    for _ in range(100):
        with pytest.raises(TimeoutError):  # a backup frame would fail here
            serve_until_backup(ws, timeout=0.2)
        body = env.op(op_id)
        if body["state"] == state:
            return body
    raise AssertionError(f"operation not {state}: {env.op(op_id)['state']}")


def test_definition_only_copy(env: Env, node: EnrolledNode) -> None:
    """Owner decision of 11 Dec: a stack with nothing to copy (here its only volume excluded,
    the other bind a system path) still gets a copy: the central writes an empty data snapshot
    with the agent's tags, then the metadata snapshot with the definition. No frame reaches
    the node and the stack is never stopped."""
    key = "container:tool-example"
    stack_id = None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        stack_id = env.stacks[key]["id"]
        exclude_all_data(env, key)
        op_id = env.start(key)["operation_id"]
        serve_reads_until(env, ws, op_id, "succeeded")

        def meta_done() -> bool:
            # The copy turns ok when the metadata snapshot is written; the operation's
            # metadata and close steps are set right after, in a transaction of their own.
            b = env.op(op_id)
            steps = {s["name"]: s["state"] for s in b["steps"]}
            return bool(b["copy"] and b["copy"]["status"] == "ok" and steps["close"] == "done")

        wait_until(meta_done)
        body = env.op(op_id)
        assert body["failure_reason"] is None and body["downtime_ms"] is None
        assert body["result"]["stack_touched"] is False
        assert body["result"]["definition_only"] is True
        assert body["copy"]["definition_only"] is True
        assert body["copy"]["data_snapshot_id"] == EMPTY
        assert body["copy"]["meta_snapshot_id"] == META
        assert {s["name"]: s["state"] for s in body["steps"]} == {
            "prepare": "done",
            "hot": "skipped",
            "stop": "skipped",
            "copy": "done",
            "start": "skipped",
            "health": "skipped",
            "metadata": "done",
            "close": "done",
        }
        assert {s["name"]: s["message"] for s in body["steps"]}["copy"] == "definition_only"
        backups = [c[1] for c in env.storage.restic_.calls if c[0] == "backup"]
        assert [b["tags"] for b in backups] == [
            [f"fw-stack={stack_id}", f"fw-op={op_id}", "fw-kind=data", f"fw-node={node.node_id}"],
            [f"fw-stack={stack_id}", f"fw-op={op_id}", "fw-kind=meta"],
        ]
        assert {b["host"] for b in backups} == {node.node_id}
        manifest = manifest_of(env.storage.restic_.trees[0])
        assert manifest["data_snapshot_id"] == EMPTY and manifest["items"] == []
        bundle = json.loads(env.storage.restic_.trees[0]["definition/bundle.json"])
        assert "docker" in bundle
        assert env.rows(select(ResourceLock)) == []
        assert env.rows(select(DataGrant)) == []  # the node never had access
        copies = env.client.get(f"/api/v1/stacks/{stack_id}/copies").json()
        assert [(c["definition_only"], c["status"]) for c in copies] == [(True, "ok")]
        # The next copy writes again (no parent from an empty tree) and is a second copy.
        env.storage.restic_.snapshots_result.clear()
        op2_id = env.start(key)["operation_id"]
        serve_reads_until(env, ws, op2_id, "succeeded")
    assert env.alerts.events == []
    assert env.alerts.resolved == ["succeeded", "complete", "succeeded", "complete"]


def test_definition_only_copy_cancelled_while_written(env: Env, node: EnrolledNode) -> None:
    """A cancel that arrives while the central writes the empty data snapshot ends the
    operation cancelled; the orphan scan then records the snapshot as a definition-only copy,
    as for an agent's snapshot written before a cancel."""
    key = "container:tool-example"
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    backups = runtime.backups
    op_id = ""

    async def cancel_now() -> None:
        if env.storage.restic_.calls and "fw-kind=data" in env.storage.restic_.calls[-1][1].get(
            "tags", []
        ):
            assert await backups.cancel(UUID(op_id)) == "pending"

    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        exclude_all_data(env, key)
        env.storage.restic_.on_backup = cancel_now
        op_id = env.start(key)["operation_id"]
        body = serve_reads_until(env, ws, op_id, "cancelled")
        env.storage.restic_.on_backup = None
        assert body["failure_reason"] == "cancelled" and body["copy"] is None
        assert env.rows(select(ResourceLock)) == []
        assert call(env.client, backups.scan_orphans) in (0, 1)  # the sweep may run first
        wait_until(lambda: bool(env.op(op_id)["copy"]))
        copy = env.op(op_id)["copy"]
        assert copy["definition_only"] is True and copy["data_snapshot_id"] == EMPTY
    assert "unknown_copy" not in env.alerts.kinds()


def test_definition_only_copy_is_never_a_parent(env: Env, node: EnrolledNode) -> None:
    """A data copy after a definition-only one takes the last data copy as parent."""
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        accept(ws, op)
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        stack = env.client.get(f"/api/v1/stacks/{env.stacks['compose:example']['id']}").json()
        included = [
            c for c in stack["components"] if c["kind"] in ("volume", "bind") and c["choosable"]
        ]
        exclude_all_data(env, "compose:example")
        op2_id = env.start()["operation_id"]
        serve_reads_until(env, ws, op2_id, "succeeded")
        for comp in included:
            env.client.patch(
                f"/api/v1/stacks/{stack['id']}/components/{comp['id']}", json={"included": None}
            )
        env.start()
        op3 = serve_until_backup(ws)
        assert op3.backup.parent_snapshot_id == SNAP_1


def test_definition_only_copy_write_fails(env: Env, node: EnrolledNode) -> None:
    """The empty data snapshot cannot be written: failed before any copy, stack untouched."""
    env.storage.restic_.fail_backup = "the destination does not answer"
    key = "container:tool-example"
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        exclude_all_data(env, key)
        op_id = env.start(key)["operation_id"]
        body = serve_reads_until(env, ws, op_id, "failed")
        assert body["failure_reason"] == "restic_failed"
        assert body["result"]["stack_touched"] is False and body["copy"] is None
        assert "does not answer" not in json.dumps(body)
        assert env.alerts.events == [("failed", "restic_failed")]
        assert env.rows(select(ResourceLock)) == []
        assert env.rows(select(BackupCopy)) == []


def test_definition_only_copy_reuses_its_snapshot(env: Env, node: EnrolledNode) -> None:
    """A crash after the empty data snapshot was written leaves the operation queued; the
    next run finds the snapshot by its tags and records it instead of writing another."""
    key = "container:tool-example"
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        exclude_all_data(env, key)
        stack_id = env.stacks[key]["id"]
        op_id = env.start(key)["operation_id"]
        env.storage.restic_.snapshots_result.append(
            {
                "id": EMPTY,
                "hostname": node.node_id,
                "tags": [
                    f"fw-stack={stack_id}",
                    f"fw-op={op_id}",
                    "fw-kind=data",
                    f"fw-node={node.node_id}",
                ],
            }
        )
        body = serve_reads_until(env, ws, op_id, "succeeded")
        assert body["copy"]["data_snapshot_id"] == EMPTY
        tags = [c[1]["tags"] for c in env.storage.restic_.calls if c[0] == "backup"]
        assert all("fw-kind=data" not in t for t in tags)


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
    runtime = runtime_of(env.client)
    held: list[tuple[str, str, str]] = []
    marked: list[bool] = []

    async def unlock() -> None:
        # The repository lock is held exclusively while restic removes its locks: the
        # database row and the in-memory mark (no grant, no central write meanwhile).
        env.storage.restic_.calls.append(("unlock", None))
        async with runtime.session_factory() as db:
            rows = list(await db.scalars(select(ResourceLock)))
            held.extend((lock.resource_type, lock.mode, str(lock.operation_id)) for lock in rows)
        marked.extend(LOCKS.in_maintenance(lock.resource_id) for lock in rows)

    env.storage.restic_.unlock_remove_all = unlock  # type: ignore[method-assign]
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id, **locked)))
        retry = serve_until_backup(ws)
        assert held == [("repository", "exclusive", op_id)]
        assert marked == [True]
        assert not any(LOCKS.in_maintenance(r.id) for r in env.rows(select(Repository)))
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


def test_stale_lock_kept_while_the_central_writes(env: Env, node: EnrolledNode) -> None:
    """A restic lock may be the central's own live one while it writes a copy's metadata: the
    stale lock is not removed then, and the backup fails as locked."""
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
        (repo,) = env.rows(select(Repository))
        LOCKS._writers[repo.id] = 1  # a central write in progress
        try:
            send(ws, pb.Frame(operation_result=backup_result(op_id, **locked)))
            env.wait_state(op_id, "failed")
            wait_until(lambda: env.alerts.events == [("failed", "preflight_locked")])
        finally:
            LOCKS._writers.pop(repo.id, None)
        assert [c for c in env.storage.restic_.calls if c[0] == "unlock"] == []
        assert not LOCKS.in_maintenance(repo.id)
        assert env.rows(select(ResourceLock)) == []


class _Held:
    async def held(self, db: object) -> bool:
        return True

    async def cutoff(self, db: object) -> datetime | None:
        return datetime.max.replace(tzinfo=UTC)


def test_stale_lock_kept_while_the_recovery_hold_lasts(env: Env, node: EnrolledNode) -> None:
    """After a restore from the catalog (stage 11, Resolved 22) a restic lock may be a live one
    of the old central or of its nodes: it is not removed, and the backup (a restore's safety
    copy is the only one allowed then) fails as locked."""
    locked = {
        "outcome": pb.OPERATION_OUTCOME_FAILED,
        "failure": pb.BACKUP_FAILURE_PREFLIGHT_LOCKED,
        "snapshot": "",
        "touched": False,
    }
    runtime = runtime_of(env.client)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        before = runtime.recovery_hold
        runtime.recovery_hold = _Held()
        try:
            send(ws, pb.Frame(operation_result=backup_result(op_id, **locked)))
            env.wait_state(op_id, "failed")
            wait_until(lambda: env.alerts.events == [("failed", "preflight_locked")])
        finally:
            runtime.recovery_hold = before
        assert [c for c in env.storage.restic_.calls if c[0] == "unlock"] == []
        assert env.rows(select(ResourceLock)) == []


def test_queued_backup_is_not_sent_while_the_recovery_hold_lasts(
    env: Env, node: EnrolledNode
) -> None:
    """A backup queued in a restored catalog (stage 11, Resolved 22) is not sent when its node
    connects while the central is held: it ends skipped ``recovery_hold``, nothing stopped."""
    runtime = runtime_of(env.client)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
    op_id = env.start()["operation_id"]  # the node is away: it waits in the queue
    assert env.op(op_id)["state"] == "waiting"
    before = runtime.recovery_hold
    runtime.recovery_hold = _Held()
    try:
        with agent_session(env.agent, node) as (ws, _):
            body = env.wait_state(op_id, "skipped")
            assert body["failure_reason"] == "recovery_hold"
            sent: list[str] = []
            with pytest.raises(TimeoutError):
                while True:
                    frame = expect_body(ws, "operation", timeout=0.5)
                    sent.append(frame.operation.type)
            assert "backup" not in sent
    finally:
        runtime.recovery_hold = before
    assert env.rows(select(ResourceLock)) == []
    ends = [
        e.detail for e in env.rows(select(AuditEntry).where(AuditEntry.action == "backup.finish"))
    ]
    assert ends and ends[-1]["reason"] == "recovery_hold"


def test_queued_backup_of_an_absent_node_ends_while_the_recovery_hold_lasts(
    env: Env, node: EnrolledNode
) -> None:
    """A backup queued in a restored catalog whose node stays away is closed by the sweep
    while held: it never goes out after the confirmation."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
    op_id = env.start()["operation_id"]
    before = runtime.recovery_hold
    runtime.recovery_hold = _Held()
    try:
        call(env.client, runtime.backups.sweep)
    finally:
        runtime.recovery_hold = before
    body = env.op(op_id)
    assert (body["state"], body["failure_reason"]) == ("skipped", "recovery_hold")
    with agent_session(env.agent, node) as (ws, _), pytest.raises(TimeoutError):
        while True:
            assert expect_body(ws, "operation", timeout=0.5).operation.type != "backup"


def test_definition_only_copy_is_not_written_while_the_recovery_hold_lasts(
    env: Env, node: EnrolledNode
) -> None:
    """A backup of a stack with nothing to copy, queued in a restored catalog, is not written
    by the central while it is held (stage 11, Resolved 22): it ends skipped
    ``recovery_hold``, with no restic write to the repository and no copy."""
    key = "container:tool-example"
    runtime = runtime_of(env.client)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        exclude_all_data(env, key)
    op_id = env.start(key)["operation_id"]  # the node is away: it waits in the queue
    assert env.op(op_id)["state"] == "waiting"
    calls = len(env.storage.restic_.calls)
    before = runtime.recovery_hold
    runtime.recovery_hold = _Held()
    try:
        with agent_session(env.agent, node):
            body = env.wait_state(op_id, "skipped")
            assert body["failure_reason"] == "recovery_hold"
    finally:
        runtime.recovery_hold = before
    assert [c for c in env.storage.restic_.calls[calls:] if c[0] == "backup"] == []
    assert env.op(op_id)["copy"] is None
    assert env.rows(select(ResourceLock)) == []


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
    env.storage.restic_.snapshots_result = [data_snap(env, op_id)]
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert env.op(op_id)["copy"] is None
    url = f"/api/v1/operations/{op_id}/close"
    r = client.post(url, json={"name": "example"})
    assert r.status_code == 403  # step-up required
    r = client.post(url, json={"name": "wrong"}, headers=step_up(c, admin.secret))
    assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
    before = env.rows(select(TotpCredential.last_used_step))
    r = client.post(url, json={"name": "example"}, headers=step_up(c, admin.secret))
    assert r.status_code == 200, r.text
    assert env.rows(select(TotpCredential.last_used_step)) != before  # code spent
    body = env.op(op_id)
    assert body["state"] == "failed" and body["failure_reason"] == "closed_by_admin"
    assert env.rows(select(ResourceLock)) == []
    assert env.rows(select(DataGrant))[0].end_reason == "revoked"
    # Once closed, the scan records the copy; the late result then reuses it. The central's
    # own background sweep may run its first scan meanwhile and record it first (0 then).
    assert call(env.client, runtime.backups.scan_orphans) in (0, 1)
    rows = env.rows(select(BackupCopy))
    assert [str(row.operation_id) for row in rows] == [op_id]
    scanned = rows[0]
    assert scanned.complete is True and scanned.definition_version_id is not None
    # A late result changes nothing but is recorded; it corrects the scanned copy.
    result = backup_result(op_id, complete=False, unreadable=2)
    entry = pb.JournalEntry(
        operation_id=op_id, state="finished", type="backup", outcome=result.outcome
    )
    with agent_session(env.agent, node, entry) as (ws, _):
        send(ws, pb.Frame(operation_result=result))
        expect_body(ws, "backup_result_ack")
        wait_until(lambda: env.op(op_id)["copy"] is not None)
        assert env.op(op_id)["state"] == "failed"
    assert "backup.late_result" in {e.action for e in env.rows(select(AuditEntry))}
    copies = env.rows(select(BackupCopy))
    assert len(copies) == 1
    assert copies[0].complete is False and copies[0].unreadable_count == 2
    assert copies[0].downtime_ms == 25_000
    assert "operation.close" in {e.action for e in env.rows(select(AuditEntry))}


def test_cancel_of_a_silent_operation_is_sent_at_once(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
        env.c.advance(seconds=91)
        call(env.client, runtime.backups.sweep)
        assert env.op(op_id)["state"] == "unknown"  # silent, connection still open
        r = env.client.post(f"/api/v1/operations/{op_id}/cancel")
        assert r.status_code == 200 and r.json()["state"] == "unknown"
        assert expect_body(ws, "cancel").cancel.operation_id == op_id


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

    # The node speaks again, then goes silent again: a new unknown period, a new alert. (The
    # admin session expired with the clock: the state is read from the database.)
    def state_is(state: str) -> bool:
        rows = env.rows(select(Operation.status).where(Operation.id == UUID(op_id)))
        return bool(rows == [state])

    with agent_session(env.agent, node, pb.JournalEntry(operation_id=op_id, state="running")) as (
        ws,
        _,
    ):
        wait_until(lambda: state_is("running"))
    wait_until(lambda: state_is("unknown"))
    env.c.advance(minutes=61)
    call(env.client, runtime.backups.sweep)
    assert env.alerts.events == [("unknown", op_id), ("unknown", op_id)]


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
        # While held after a recovery (stage 11) the periodic retry and scan wait: they write
        # to and lock repositories the old central may still be pruning.
        before, runtime.recovery_hold = runtime.recovery_hold, _Held()
        try:
            calls = len(env.storage.restic_.calls)
            call(env.client, runtime.backups._meta_round)
            assert env.op(op_id)["copy"]["status"] == "meta_pending"
            assert len(env.storage.restic_.calls) == calls
        finally:
            runtime.recovery_hold = before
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
        data_snap(env, op_id),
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
        # A snapshot that names the operation but comes from another host, or carries another
        # stack's tag, is not this operation's copy.
        foreign_host = data_snap(env, op_id, SNAP_2, hostname=str(UUID(int=7)))
        foreign_stack = data_snap(env, op_id, "3" * 64)
        foreign_stack["tags"][0] = f"fw-stack={env.stacks['container:tool-example']['id']}"
        env.storage.restic_.snapshots_result = [foreign_host, foreign_stack]
        assert call(env.client, runtime.backups.scan_orphans) == 0
        assert env.alerts.kinds().count("unknown_copy") == 2
        env.storage.restic_.snapshots_result = [
            data_snap(
                env,
                op_id,
                time="2026-12-10T10:00:02Z",
                summary={"total_bytes_processed": 207, "data_added": 180},
            )
        ]
        assert call(env.client, runtime.backups.scan_orphans) == 1
        assert call(env.client, runtime.backups.scan_orphans) == 0

        def copied() -> bool:
            copy = env.op(op_id)["copy"]
            return bool(copy and copy["data_snapshot_id"] == SNAP_1)

        wait_until(copied)
        copy = env.rows(select(BackupCopy))[0]
        assert copy.complete is False and copy.unreadable_count == 2


def test_orphan_scan_goes_on_when_a_copy_is_recorded_meanwhile(
    env: Env, node: EnrolledNode
) -> None:
    """The scan's copy insert loses a race on the unique (repository, snapshot) index (another
    copy recorded the same snapshot meanwhile): the scan adds nothing for that snapshot, goes
    on with the next ones and still raises the unknown-copy alerts it collected."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        result = backup_result(op_id, snapshot="")
        result.backup.warnings.append("copy_outcome_unknown")
        send(ws, pb.Frame(operation_result=result))
        env.wait_state(op_id, "succeeded")
    env.storage.restic_.snapshots_result = [
        data_snap(env, op_id),
        {"id": "9" * 64, "tags": ["fw-op=not-ours", "fw-kind=data"]},
    ]

    def lose_the_race(session: Session, *_: Any) -> None:
        if any(isinstance(o, BackupCopy) and o.data_snapshot_id == SNAP_1 for o in session.new):
            raise IntegrityError("INSERT INTO backup_copies", {}, Exception("unique"))

    event.listen(Session, "before_flush", lose_the_race)
    try:
        assert call(env.client, runtime.backups.scan_orphans) == 0
    finally:
        event.remove(Session, "before_flush", lose_the_race)
    assert ("unknown_copy", "9" * 64) in env.alerts.events
    assert env.rows(select(BackupCopy)) == []
    # The next scan records the copy.
    assert call(env.client, runtime.backups.scan_orphans) == 1


def test_roles_and_downtime_question(env: Env, node: EnrolledNode) -> None:
    client, c, admin = env.client, env.c, env.admin
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        stack_id = env.stacks["compose:example"]["id"]

        def estimate() -> Any:
            return client.get(f"/api/v1/stacks/{stack_id}/estimate").json()

        # Nothing measured, nothing said.
        assert estimate() == {"limit_s": 1800, "question": None}
        # The node measured: the stack would stay stopped 47 minutes, so it was not stopped.
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        assert op.backup.check_downtime is True and op.backup.downtime_limit_s == 1800
        accept(ws, op)
        refused = backup_result(
            op_id,
            outcome=pb.OPERATION_OUTCOME_FAILED,
            failure=pb.BACKUP_FAILURE_DOWNTIME_EXPECTED,
            snapshot="",
            touched=False,
        )
        refused.backup.expected_downtime_s = 2820
        refused.backup.expected_bytes = 282_000_000_000
        send(ws, pb.Frame(operation_result=refused))
        env.wait_state(op_id, "failed")
        assert env.op(op_id)["failure_reason"] == "downtime_expected"
        assert env.op(op_id)["downtime_ms"] is None
        assert estimate()["question"] == {
            "operation_id": op_id,
            "expected_s": 2820,
            "expected_bytes": 282_000_000_000,
            "suggested_minutes": 60,
        }
        # The yes is a longer limit, for this stack only.
        r = client.put(
            f"/api/v1/stacks/{stack_id}/backup-settings",
            json={"max_downtime_minutes": 60, "health_timeout_minutes": 10},
        )
        assert r.status_code == 200
        assert estimate() == {"limit_s": 3600, "question": None}
        op_id = env.start()["operation_id"]
        op = serve_until_backup(ws)
        assert op.backup.downtime_limit_s == 3600 and op.backup.health_timeout_s == 600
        accept(ws, op)
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")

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
            assert obs.get(f"/api/v1/stacks/{stack_id}/estimate").status_code == 403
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


def test_orphan_scan_after_purge(env: Env, node: EnrolledNode) -> None:
    """A copy whose operation expired is known by its snapshot id: no "unknown copy" alert
    when a recent backup makes the scan read the repository again."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        old_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(old_id)))
        env.wait_state(old_id, "succeeded")
        wait_until(lambda: _steps(env, old_id)["metadata"]["state"] == "done")
    # Purged as 181 days from now (the clock stays: the node certificate would expire).
    later = env.c.now + timedelta(days=181)
    assert call(env.client, runtime.backups.purge, later) == 1
    with agent_session(env.agent, node) as (ws, _):
        new_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(new_id, snapshot=SNAP_2)))
        env.wait_state(new_id, "succeeded")
    env.storage.restic_.snapshots_result = [
        data_snap(env, old_id, SNAP_1),
        data_snap(env, new_id, SNAP_2),
    ]
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert "unknown_copy" not in env.alerts.kinds()


def test_malformed_snapshot_id_is_not_recorded(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id, snapshot="../not-a-snapshot")))
        body = env.wait_state(op_id, "succeeded")
        assert body["copy"] is None
        assert "invalid_snapshot_id" in body["result"]["warnings"]
        # The next backup has no parent.
        second = env.start()["operation_id"]
        op = serve_until_backup(ws)
        assert op.operation_id == second and op.backup.parent_snapshot_id == ""
    assert env.rows(select(BackupCopy)) == []


def test_concurrent_requests_queue_one_backup(env: Env, node: EnrolledNode) -> None:
    import asyncio

    from ferryway_central.backup.service import BackupRefusedError

    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    service = runtime.backups
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        stack_id = UUID(env.stacks["compose:example"]["id"])

        async def both() -> list[Any]:
            return list(
                await asyncio.gather(
                    service.request(stack_id, "admin"),
                    service.request(stack_id, "admin"),
                    return_exceptions=True,
                )
            )

        results = call(env.client, both)
        refused = [r for r in results if isinstance(r, BackupRefusedError)]
        assert len(refused) == 1 and refused[0].code == "backup_already_queued"
        open_ops = env.rows(select(Operation).where(Operation.type == "backup"))
        assert len(open_ops) == 1
        serve_until_backup(ws)


def test_cancel_during_dispatch_leaves_no_lock(env: Env, node: EnrolledNode) -> None:
    """A cancel that lands while the dispatch reads the operation wins; no lock stays on the
    cancelled operation and the node takes the next backup."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    service = runtime.backups
    real = env.storage.repository_for
    cancelled: list[str] = []

    async def racing(stack_id: UUID, destination_id: UUID | None = None) -> Any:
        async with runtime.session_factory() as db:
            op_id = await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == stack_id, Operation.status == "pending"
                )
            )
        if op_id is not None and not cancelled:
            cancelled.append(str(op_id))
            assert await service.cancel(op_id) == "cancelled"
        return await real(stack_id, destination_id)

    env.storage.repository_for = racing  # type: ignore[method-assign]
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        wait_until(lambda: cancelled == [op_id])
        env.wait_state(op_id, "cancelled")
        call(env.client, service.idle)
        assert env.rows(select(ResourceLock)) == []
        second = env.start()["operation_id"]
        assert serve_until_backup(ws).operation_id == second


def test_locks_of_final_operations_are_freed(env: Env, node: EnrolledNode) -> None:
    """A lock left on a final operation (a crash between the result and the release, for
    example after the metadata snapshot) is freed by the sweep and at start."""
    from ferryway_central.db.models_operations import LockMode, LockResource

    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        wait_until(lambda: env.op(op_id)["copy"]["status"] == "ok")
        wait_until(lambda: env.rows(select(ResourceLock)) == [])

        async def add_lock() -> None:
            async with runtime.session_factory() as db:
                db.add(
                    ResourceLock(
                        resource_type=LockResource.REPOSITORY.value,
                        resource_id=REPO_ID,
                        operation_id=UUID(op_id),
                        mode=LockMode.SHARED.value,
                    )
                )
                await db.flush()
                assert len(list(await db.scalars(select(ResourceLock)))) == 1
                await db.commit()

        def leave_lock() -> None:
            call(env.client, add_lock)

        # The service's own 2-second sweep may free it before the calls below (seen under
        # load on PostgreSQL): the lock is only checked inside its transaction.
        leave_lock()
        call(env.client, runtime.backups.recover)
        assert env.rows(select(ResourceLock)) == []
        leave_lock()
        call(env.client, runtime.backups.sweep)
        assert env.rows(select(ResourceLock)) == []
        second = env.start()["operation_id"]
        assert serve_until_backup(ws).operation_id == second


def test_bind_with_docker_data_fails_in_preparation(env: Env, node: EnrolledNode) -> None:
    inv = fx.default_inventory()
    app = inv.stacks[0].containers[0]
    app.mounts.append(fx.bind("/var/lib", "/host-lib"))
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        with pytest.raises(TimeoutError):  # reads answered, no backup sent
            serve_until_backup(ws, inventory=inv, timeout=3)
        body = env.wait_state(op_id, "failed")
        assert body["failure_reason"] == "unsafe_path"
        assert "/var/lib" in body["detail"] and "Docker" in body["detail"]
        assert body["result"]["stack_touched"] is False


def test_unsafe_components_rule() -> None:
    from ferryway_central.backup.service import _unsafe_component
    from ferryway_central.db.models import Component

    def comp(kind: str, key: str, **summary: Any) -> Component:
        return Component(kind=kind, key=key, summary=summary)

    ok = [comp("bind", "/srv/example/data"), comp("volume", "example_pgdata")]
    assert _unsafe_component(ok, "/var/lib/docker") is None
    for path in ("/", "/srv", "/srv/docker-root"):
        msg = _unsafe_component([comp("bind", path)], "/srv/docker-root/data")
        assert msg is not None and path in msg, path
    assert _unsafe_component([comp("bind", "/var/lib")], None) is not None  # default root
    # containerd's data directory is an ordinary folder (owner decision of 11 Dec): a bind on
    # it, below it, or holding it while Docker's root is elsewhere is copied.
    for path in ("/var/lib/containerd", "/var/lib/containerd/io.containerd.content.v1.content"):
        assert _unsafe_component([comp("bind", path)], None) is None, path
    for path in ("/var", "/var/lib"):
        assert _unsafe_component([comp("bind", path)], "/srv/docker-root/data") is None, path
    on_containerd = comp("volume", "example_images", bind_device="/var/lib/containerd")
    assert _unsafe_component([on_containerd], None) is None
    backed = comp("volume", "example_host", bind_device="/proc")
    assert "system path" in (_unsafe_component([backed], None) or "")
    excluded = comp("bind", "/var")
    excluded.included_override = False
    assert _unsafe_component([excluded], None) is None


def test_close_is_refused_without_spending_the_code(env: Env, node: EnrolledNode) -> None:
    """The step-up code and the audit entry are written with the close itself: a close that
    is refused (a result arrived meanwhile) spends nothing and records nothing."""
    from ferryway_central.backup.service import BackupRefusedError

    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    service = runtime.backups
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
    confirmed: list[str] = []

    async def confirm(db: Any, op: Operation) -> None:
        confirmed.append(str(op.id))

    async def close() -> None:
        with pytest.raises(BackupRefusedError):
            await service.close_as_failed(UUID(op_id), "admin", confirm=confirm)

    env.wait_state(op_id, "unknown")
    send_result = backup_result(op_id)
    entry = pb.JournalEntry(
        operation_id=op_id,
        state="finished",
        type="backup",
        outcome=send_result.outcome,
        backup=send_result.backup,
    )
    with agent_session(env.agent, node, entry):
        env.wait_state(op_id, "succeeded")
    call(env.client, close)
    assert confirmed == []


@pytest.mark.skipif(not PG_URL, reason="row locks: PostgreSQL only (SQLite serialises writers)")
def test_frame_waits_for_a_close_in_progress(env: Env, node: EnrolledNode) -> None:
    """An admin close holds the operation row; a progress frame read before it commits must
    not bring the closed operation back to ``running`` (lost update)."""
    import asyncio

    from ferryway_central.clock import utcnow

    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    backups = runtime.backups
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.wait_state(op_id, "running")
    env.wait_state(op_id, "unknown")
    with agent_session(env.agent, node) as (ws, _):

        async def interleave() -> bool:
            conn = backups._conn(UUID(node.node_id))
            assert conn is not None
            async with runtime.session_factory() as db:
                op = await db.scalar(
                    select(Operation).where(Operation.id == UUID(op_id)).with_for_update()
                )
                assert op is not None and op.status == "unknown"
                op.status, op.finished_at, op.failure_reason = "failed", utcnow(), "closed_by_admin"
                await db.flush()
                frame = pb.Progress(operation_id=op_id, step="copy", percent=10)
                task = asyncio.create_task(backups.on_progress(conn, frame))
                await asyncio.sleep(0.5)
                blocked = not task.done()
                await db.commit()
            await task
            return blocked

        assert call(env.client, interleave) is True
        assert env.op(op_id)["state"] == "failed"


def _finish(env: Env, ws: WebSocketTestSession, snapshot: str = SNAP_1) -> str:
    op_id: str = env.start()["operation_id"]
    accept(ws, serve_until_backup(ws))
    send(ws, pb.Frame(operation_result=backup_result(op_id, snapshot=snapshot)))
    env.wait_state(op_id, "succeeded")
    return op_id


def _steps(env: Env, op_id: str) -> dict[str, Any]:
    return {s["name"]: s for s in env.op(op_id)["steps"]}


def test_reused_snapshot_id_is_not_recorded(env: Env, node: EnrolledNode) -> None:
    """A node reporting the snapshot of an older copy gets no second copy row: retention
    forgets by id and would take the older copy's data with the new one."""
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        first = _finish(env, ws)
        wait_until(lambda: _steps(env, first)["metadata"]["state"] == "done")
        second = _finish(env, ws)  # the fake agent reports SNAP_1 again
        body = env.op(second)
        assert body["copy"] is None and "snapshot_reused" in body["result"]["warnings"]
    assert [c.data_snapshot_id for c in env.rows(select(BackupCopy))] == [SNAP_1]


def test_unverified_data_snapshot_drops_the_copy(env: Env, node: EnrolledNode) -> None:
    """The reported snapshot is not among the operation's data snapshots (another host or
    stack, other tags): the copy is removed and the "unknown copy" alert raised."""
    env.storage.restic_.honest_node = False
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        env.storage.restic_.snapshots_result = [
            data_snap(env, op_id, hostname=str(UUID(int=7)))  # written by another host
        ]
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        wait_until(lambda: _steps(env, op_id)["metadata"]["state"] == "failed")
    assert env.rows(select(BackupCopy)) == []
    body = env.op(op_id)
    assert body["copy"] is None and "snapshot_not_verified" in body["result"]["warnings"]
    assert ("unknown_copy", SNAP_1) in env.alerts.events
    assert "backup.copy_refused" in {e.action for e in env.rows(select(AuditEntry))}
    assert not [c for c in env.storage.restic_.calls if c[0] == "backup"]  # nothing written


def test_forged_metadata_snapshot_is_not_adopted(env: Env, node: EnrolledNode) -> None:
    """A metadata snapshot tagged for the operation but not written by the central (the node
    knows the tags and the password) is never adopted: a new one is written, and the orphan
    scan reports the stray one."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    forged = "f" * 64
    restic = env.storage.restic_
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        assert env.node is not None
        restic.snapshots_result = [
            {
                "id": forged,
                "hostname": env.node.node_id,
                "tags": [f"fw-op={op_id}", "fw-kind=meta"],
            }
        ]
        restic.files[forged] = {
            "manifest.json": json.dumps(
                {"data_snapshot_id": SNAP_1, "operation_id": op_id, "definition": None}
            ).encode(),
            "definition/bundle.json": b'{"files":"chosen by the node"}',
        }
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id)))
        env.wait_state(op_id, "succeeded")
        wait_until(lambda: _steps(env, op_id)["metadata"]["state"] == "done")
    copy = env.rows(select(BackupCopy))[0]
    assert copy.meta_snapshot_id == META and copy.status == "ok"
    assert len([c for c in restic.calls if c[0] == "backup"]) == 1
    restic.snapshots_result.append(data_snap(env, op_id))
    call(env.client, runtime.backups.scan_orphans)
    assert ("unknown_copy", forged) in env.alerts.events


def test_own_metadata_snapshot_is_adopted(env: Env, node: EnrolledNode) -> None:
    """The central's own snapshot left by a crash before it was recorded is adopted once its
    manifest and bundle match the catalogue."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    restic = env.storage.restic_
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = _finish(env, ws)
        wait_until(lambda: _steps(env, op_id)["metadata"]["state"] == "done")
    written = restic.files[META]
    own = "c" * 64
    assert env.node is not None
    restic.snapshots_result = [
        {"id": own, "hostname": env.node.node_id, "tags": [f"fw-op={op_id}", "fw-kind=meta"]}
    ]
    restic.files[own] = written

    async def forget_record() -> None:
        async with runtime.session_factory() as db:
            copy = (await db.scalars(select(BackupCopy))).one()
            copy.status, copy.meta_snapshot_id = "meta_pending", None
            await db.commit()

    call(env.client, forget_record)
    assert call(env.client, runtime.backups.retry_metadata) == 1
    copy = env.rows(select(BackupCopy))[0]
    assert copy.meta_snapshot_id == own and copy.manifest is not None
    assert len([c for c in restic.calls if c[0] == "backup"]) == 1


def test_orphan_scan_sees_every_snapshot(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = _finish(env, ws)
        wait_until(lambda: _steps(env, op_id)["metadata"]["state"] == "done")
    env.storage.restic_.snapshots_result = [
        data_snap(env, op_id),  # the copy's data snapshot: known
        {"id": META, "tags": [f"fw-op={op_id}", "fw-kind=meta"]},  # its metadata: known
        {"id": "a" * 64, "tags": []},  # no tags
        {"id": "b" * 64, "tags": ["fw-kind=other"]},
        data_snap(env, op_id, "d" * 64),  # a second data snapshot of the same operation
    ]
    assert call(env.client, runtime.backups.scan_orphans) == 0
    unknown = {v for k, v in env.alerts.events if k == "unknown_copy"}
    assert unknown == {"a" * 64, "b" * 64, "d" * 64}


def test_unexpected_metadata_error_is_a_failed_attempt(
    env: Env, node: EnrolledNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error other than restic's (a definition that no longer decrypts) must not leave the
    step running, and the retry round must still reach the orphan scan."""
    from ferryway_central.backup import metadata

    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    backups = runtime.backups

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("test-only definition content")

    monkeypatch.setattr(metadata.bundles, "decrypt", broken)
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = _finish(env, ws)
        wait_until(lambda: _steps(env, op_id)["metadata"]["state"] == "failed")
    copy = env.rows(select(BackupCopy))[0]
    assert copy.status == "meta_pending" and copy.meta_attempts == 1
    assert copy.meta_error == metadata.UNEXPECTED
    scanned: list[bool] = []
    scan = backups.scan_orphans

    async def spy(now: Any = None) -> int:
        scanned.append(True)
        return await scan(now)

    monkeypatch.setattr(backups, "scan_orphans", spy)
    call(env.client, backups._meta_round)
    assert scanned == [True]
    assert env.rows(select(BackupCopy))[0].meta_attempts == 2


def test_backup_alerts_open_and_resolve_through_stage7(env: Env, node: EnrolledNode) -> None:
    """The real stage 7 adapter behind the backup: a failure opens its alerts, the next good
    backup resolves them, and a later failure opens a new alert (not a silent repeat)."""
    from ferryway_central.notify.backup_hooks import AlertBackupHooks

    runtime = runtime_of(env.client)
    runtime.backup_alerts = AlertBackupHooks(runtime.session_factory)

    def alerts(state: str) -> dict[str, list[dict[str, Any]]]:
        items = env.client.get("/api/v1/alerts", params={"state": state}).json()["items"]
        out: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            out.setdefault(item["event"], []).append(item)
        return out

    def run(snapshot: str, **kwargs: Any) -> str:
        op_id = str(env.start()["operation_id"])
        accept(ws, serve_until_backup(ws))
        send(ws, pb.Frame(operation_result=backup_result(op_id, snapshot=snapshot, **kwargs)))
        expect_body(ws, "backup_result_ack")
        return op_id

    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        failed = run(
            SNAP_1,
            outcome=pb.OPERATION_OUTCOME_FAILED,
            failure=pb.BACKUP_FAILURE_RESTART_UNHEALTHY,
            healthy=False,
        )
        env.wait_state(failed, "failed")
        wait_until(lambda: "stack_not_restarted" in alerts("open"))
        opened = alerts("open")
        assert opened["backup_failed"][0]["severity"] == "high"
        assert opened["backup_failed"][0]["params"]["reason"] == "restart_unhealthy"
        assert opened["stack_not_restarted"][0]["severity"] == "critical"
        assert opened["stack_not_restarted"][0]["params"]["container"] == "example-db-1"
        assert opened["stack_not_restarted"][0]["params"]["container_state"] == "running"
        first_failure = opened["backup_failed"][0]["id"]

        ok = run(SNAP_2, complete=False, unreadable=1)
        env.wait_state(ok, "succeeded")
        wait_until(lambda: "copy_incomplete" in alerts("open"))
        still = alerts("open")
        assert "backup_failed" not in still and "stack_not_restarted" not in still
        closed = alerts("closed")
        assert {"backup_failed", "stack_not_restarted"} <= set(closed)

        complete = run("3" * 64)
        env.wait_state(complete, "succeeded")
        wait_until(lambda: "copy_incomplete" in alerts("closed"))

        again = run(
            "4" * 64,
            outcome=pb.OPERATION_OUTCOME_FAILED,
            failure=pb.BACKUP_FAILURE_RESTART_UNHEALTHY,
            healthy=False,
        )
        env.wait_state(again, "failed")
        wait_until(lambda: "backup_failed" in alerts("open"))
        assert alerts("open")["backup_failed"][0]["id"] != first_failure


def test_first_pass_alone_is_never_a_copy(env: Env, node: EnrolledNode) -> None:
    """The first pass worked, the backup did not (downtime limit): no copy, no parent for the
    next backup, no "unknown copy" alert."""
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        env.storage.restic_.snapshots_result = [hot_snap(env, op_id)]
        assert call(env.client, runtime.backups.scan_orphans) == 0  # still running
        send(
            ws,
            pb.Frame(
                operation_result=hot_result(
                    op_id,
                    outcome=pb.OPERATION_OUTCOME_TIMED_OUT,
                    failure=pb.BACKUP_FAILURE_DOWNTIME_LIMIT,
                    snapshot="",
                )
            ),
        )
        env.wait_state(op_id, "failed")
        assert call(env.client, runtime.backups.scan_orphans) == 0
        assert env.rows(select(BackupCopy)) == []
        assert not [e for e in env.alerts.events if e[0] == "unknown_copy"]
        second = env.start()["operation_id"]
        op = serve_until_backup(ws)
        assert op.operation_id == second and op.backup.parent_snapshot_id == ""


def test_forged_first_pass_snapshot_is_unknown(env: Env, node: EnrolledNode) -> None:
    runtime = runtime_of(env.client)
    assert runtime.backups is not None
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = _finish(env, ws)
    env.storage.restic_.snapshots_result = [
        data_snap(env, op_id),
        hot_snap(env, op_id, hostname="another-node"),
    ]
    assert call(env.client, runtime.backups.scan_orphans) == 0
    assert ("unknown_copy", SNAP_HOT) in env.alerts.events


def test_first_pass_step_and_summary(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        op_id = env.start()["operation_id"]
        accept(ws, serve_until_backup(ws))
        result = hot_result(op_id)
        result.backup.full_check_reason = "hidden_change"
        result.backup.steps.add(operation_id=op_id, step="hot", state="done", at_unix_ms=1)
        send(ws, pb.Frame(operation_result=result))
        body = env.wait_state(op_id, "succeeded")
    names = [s["name"] for s in body["steps"]]
    assert names[:4] == ["prepare", "hot", "stop", "copy"]
    assert _steps(env, op_id)["hot"]["state"] == "done"
    assert body["result"]["hot"]["total_bytes_processed"] == 5000
    assert body["result"]["full_check"] == "hidden_change"
    # What the backup added to the destination is what both passes sent.
    assert body["copy"]["data_added_bytes"] == 4000 + 180


def test_safety_option_reaches_the_node(env: Env, node: EnrolledNode) -> None:
    with agent_session(env.agent, node) as (ws, _):
        setup_node(env, ws)
        url = f"/api/v1/stacks/{env.stacks['compose:example']['id']}"
        assert env.client.get(url).json()["full_check"] is False
        limits = {"max_downtime_minutes": 30, "health_timeout_minutes": 5}
        r = env.client.put(f"{url}/backup-settings", json={**limits, "full_check": True})
        assert r.status_code == 200 and r.json()["full_check"] is True
        # A client that does not send the option leaves it as it is.
        r = env.client.put(f"{url}/backup-settings", json=limits)
        assert r.json()["full_check"] is True
        assert env.client.get(url).json()["full_check"] is True
        env.start()
        assert serve_until_backup(ws).backup.full_check is True
