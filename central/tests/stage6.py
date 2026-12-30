"""Helpers for stage 6 tests: a fake destination (storage interface and restic), recording
alert hooks, and a fake agent that answers the preparation reads and backup operations over
the channel. Every value is invented."""

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from ferryway_central.backup.alerting import OperationRef
from ferryway_central.backup.storage import RepositoryRef, Space, StorageError
from ferryway_central.db.models_destinations import (
    Destination,
    DestinationKind,
    Repository,
    RepositoryStatus,
)
from ferryway_central.ids import uuid7
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restic import ResticError
from ferryway_central.runtime import Runtime
from tests import inventory_fixtures as fx
from tests.agents import EnrolledNode, channel, connect, recv, send
from tests.stage4 import compose_result, container_result

REPO_ID = UUID("01930000-0000-7000-8000-00000000aa01")
DEST_ID = UUID("01930000-0000-7000-8000-00000000dd01")
SNAP_1 = "1" * 64
SNAP_2 = "2" * 64
META = "e" * 64
EMPTY = "d" * 64
"""The empty data snapshot the central writes for a definition-only copy."""


def ls_nodes() -> list[dict[str, Any]]:
    """``restic ls --json`` nodes of a data snapshot of ``compose:example``."""
    vol = "/data/volumes/example_pgdata"
    bnd = "/data/binds/srv/example/app/data"
    return [
        {"struct_type": "node", "path": "/data", "type": "dir"},
        {"struct_type": "node", "path": "/data/volumes", "type": "dir"},
        {"struct_type": "node", "path": vol, "type": "dir"},
        {"struct_type": "node", "path": f"{vol}/base", "type": "dir"},
        {"struct_type": "node", "path": f"{vol}/base/1", "type": "file", "size": 100},
        {"struct_type": "node", "path": f"{vol}/base/1-link", "type": "file", "size": 100},
        {"struct_type": "node", "path": f"{vol}/current", "type": "symlink"},
        {"struct_type": "node", "path": f"{vol}/pipe", "type": "fifo"},
        {"struct_type": "node", "path": "/data/binds", "type": "dir"},
        {"struct_type": "node", "path": bnd, "type": "dir"},
        {"struct_type": "node", "path": f"{bnd}/notes.txt", "type": "file", "size": 7},
    ]


@dataclass
class FakeRestic:
    snapshots_result: list[dict[str, Any]] = field(default_factory=list)
    fail_backup: str | None = None
    calls: list[tuple[str, Any]] = field(default_factory=list)
    trees: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, dict[str, bytes]] = field(default_factory=dict)
    """Content of snapshots for ``dump``: id -> {path relative to the tree root: bytes}."""
    honest_node: bool = True
    """The node wrote the data snapshot it reported: a query by ``fw-op`` and
    ``fw-kind=data`` with no listed match answers that copy's snapshot as the agent tags it."""
    runtime: Runtime | None = None
    empty_ids: list[str] = field(default_factory=list)
    """Empty data snapshots written so far (definition-only copies): ``EMPTY``, then others."""
    on_backup: Callable[[], Awaitable[None]] | None = None
    """Awaited when a backup starts (e.g. to cancel the operation while it writes)."""

    async def snapshots(self, tags: Any) -> list[dict[str, Any]]:
        self.calls.append(("snapshots", list(tags)))
        wanted = set(tags)
        found = [s for s in self.snapshots_result if wanted <= set(s.get("tags", []))]
        op_tag = next((t for t in wanted if t.startswith("fw-op=")), None)
        if found or not self.honest_node or op_tag is None or "fw-kind=data" not in wanted:
            return found
        assert self.runtime is not None
        from sqlalchemy import select

        from ferryway_central.db.models_operations import BackupCopy

        async with self.runtime.session_factory() as db:
            copy = await db.scalar(
                select(BackupCopy).where(BackupCopy.operation_id == UUID(op_tag[6:]))
            )
        if copy is None:
            return []
        return [
            {
                "id": copy.data_snapshot_id,
                "hostname": str(copy.node_id),
                "tags": [f"fw-stack={copy.stack_id}", op_tag, "fw-kind=data"],
            }
        ]

    async def dump(self, snapshot_id: str, path: str) -> bytes:
        self.calls.append(("dump", (snapshot_id, path)))
        for rel, content in self.files.get(snapshot_id, {}).items():
            if path.endswith("/" + rel):
                return content
        raise ResticError("path not found in snapshot", code="failed", exit_code=1)

    async def ls(self, snapshot_id: str) -> list[dict[str, Any]]:
        self.calls.append(("ls", snapshot_id))
        if snapshot_id == EMPTY or snapshot_id in self.empty_ids:
            return [{"struct_type": "node", "path": "/ferryway", "type": "dir"}]
        return ls_nodes()

    async def backup(self, root: Path, *, host: str, tags: Any, parent: str | None) -> Any:
        self.calls.append(("backup", {"host": host, "tags": list(tags), "parent": parent}))
        if self.on_backup is not None:
            await self.on_backup()
        if self.fail_backup:
            raise ResticError(self.fail_backup, code="failed", exit_code=1)
        if "fw-kind=data" in tags:
            # The central's empty data snapshot of a definition-only copy: listed from now on.
            assert not any(root.iterdir()), "the data tree of a definition-only copy is empty"
            new_id = EMPTY if not self.empty_ids else f"{len(self.empty_ids):x}".rjust(64, "c")
            self.empty_ids.append(new_id)
            self.snapshots_result.append({"id": new_id, "hostname": host, "tags": list(tags)})
            return {"message_type": "summary", "snapshot_id": new_id, "total_duration": 0.5}
        files = {
            str(p.relative_to(root)): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }
        self.trees.append(files)
        self.files[META] = {
            str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
        }
        return {"message_type": "summary", "snapshot_id": META}

    async def unlock_remove_all(self) -> None:
        self.calls.append(("unlock", None))


@dataclass
class FakeStorage:
    """Stage 5 stand-in for the backup: real destination and repository rows (the grant and
    the foreign keys need them), no rclone or restic. The first stack gets ``REPO_ID``."""

    restic_: FakeRestic = field(default_factory=FakeRestic)
    fail: StorageError | None = None
    free_bytes: int | None = 50 * 1024**3
    ensured: list[UUID] = field(default_factory=list)
    asked: list[UUID | None] = field(default_factory=list)
    """The destination each request named (a schedule's), None for the stack's own."""
    runtime: Runtime | None = None
    repos: dict[UUID, UUID] = field(default_factory=dict)

    async def repository_for(
        self, stack_id: UUID, destination_id: UUID | None = None
    ) -> RepositoryRef:
        self.asked.append(destination_id)
        if self.fail is not None and self.fail.code == "no_destination":
            raise self.fail
        if stack_id not in self.repos:
            repo_id = REPO_ID if not self.repos else uuid7()
            if self.runtime is not None:
                await add_repository(self.runtime, stack_id, repo_id)
            self.repos[stack_id] = repo_id
        return RepositoryRef(self.repos[stack_id], DEST_ID)

    async def ensure_repository(
        self, repository_id: UUID, destination_id: UUID | None = None
    ) -> None:
        if self.fail is not None:
            raise self.fail
        self.ensured.append(repository_id)

    async def space(self, repository_id: UUID) -> Space:
        return Space(self.free_bytes, None)

    def restic(self, repository_id: UUID) -> FakeRestic:
        self.restic_.runtime = self.runtime
        return self.restic_


async def add_repository(runtime: Runtime, stack_id: UUID, repo_id: UUID = REPO_ID) -> None:
    """The destination ``DEST_ID`` (once) and a ready repository of ``stack_id`` on it."""
    async with runtime.session_factory() as db:
        if await db.get(Destination, DEST_ID) is None:
            db.add(
                Destination(
                    id=DEST_ID,
                    name="nas-example",
                    kind=DestinationKind.LOCAL.value,
                    params={"path": "/srv/backups-example"},
                )
            )
            await db.flush()
        if await db.get(Repository, repo_id) is None:
            db.add(
                Repository(
                    id=repo_id,
                    stack_id=stack_id,
                    destination_id=DEST_ID,
                    path=f"repos/{repo_id}",
                    status=RepositoryStatus.READY.value,
                )
            )
        await db.commit()


@dataclass
class RecordingAlerts:
    events: list[tuple[str, Any]] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)

    async def operation_unknown(self, op: OperationRef, since: datetime) -> None:
        self.events.append(("unknown", str(op.operation_id)))

    async def backup_failed(self, op: OperationRef, reason: str, stack_touched: bool) -> None:
        self.events.append(("failed", reason))

    async def copy_incomplete(self, op: OperationRef, unreadable_count: int) -> None:
        self.events.append(("incomplete", unreadable_count))

    async def stack_not_restarted(
        self, op: OperationRef, containers: list[tuple[str, str]]
    ) -> None:
        self.events.append(("not_restarted", [name for name, _ in containers]))

    async def unknown_copy(self, repository_id: UUID, snapshot_id: str, operation_tag: str) -> None:
        self.events.append(("unknown_copy", snapshot_id))

    async def backup_succeeded(self, op: OperationRef) -> None:
        self.resolved.append("succeeded")

    async def stack_restarted(self, op: OperationRef) -> None:
        self.resolved.append("restarted")

    async def copy_complete(self, op: OperationRef) -> None:
        self.resolved.append("complete")

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]


def runtime_of(client: TestClient) -> Runtime:
    runtime: Runtime = client.app.state.runtime  # type: ignore[attr-defined]
    return runtime


def call(client: TestClient, fn: Callable[..., Any], *args: Any) -> Any:
    """Run an async function on the app's event loop."""
    assert client.portal is not None
    return client.portal.call(fn, *args)


def resync(ws: WebSocketTestSession, *entries: pb.JournalEntry) -> None:
    send(ws, pb.Frame(resync=pb.Resync(entries=list(entries))))


@contextmanager
def agent_session(
    agent: TestClient, node: EnrolledNode, *entries: pb.JournalEntry
) -> Iterator[tuple[WebSocketTestSession, pb.Welcome]]:
    """A connection that sends Hello and Resync like the stage 6 agent."""
    with channel(agent, node.fingerprint) as ws:
        welcome = connect(ws)
        resync(ws, *entries)
        yield ws, welcome


READS = {"compose:example": compose_result(), "container:tool-example": container_result()}


def next_body(ws: WebSocketTestSession, timeout: float = 5.0) -> pb.Frame:
    frame = recv(ws, timeout)
    assert isinstance(frame, pb.Frame), frame
    return frame


def serve_until_backup(
    ws: WebSocketTestSession, *, inventory: pb.Inventory | None = None, timeout: float = 5.0
) -> pb.Operation:
    """Answer inventory and definition reads until a backup operation arrives; other frames
    (acks) are skipped."""
    count = 0
    while True:
        frame = next_body(ws, timeout)
        if frame.WhichOneof("body") != "operation":
            continue
        op = frame.operation
        if op.type == "backup":
            return op
        send(ws, pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op.operation_id)))
        if op.type == "inventory":
            count += 1
            inv = pb.Inventory()
            inv.CopyFrom(inventory or fx.default_inventory())
            inv.operation_id = op.operation_id
            inv.inventory_id = f"inv-prep-{op.operation_id[:8]}-{count}"
            send(ws, pb.Frame(inventory=inv))
            result = pb.OperationResult(
                operation_id=op.operation_id,
                outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                inventory=pb.InventoryResult(inventory_id=inv.inventory_id, chunk_count=1),
            )
        else:
            result = pb.OperationResult()
            result.CopyFrom(READS[op.read_definition.stack_key])
            result.operation_id = op.operation_id
        send(ws, pb.Frame(operation_result=result))


def expect_body(ws: WebSocketTestSession, body: str, timeout: float = 5.0) -> pb.Frame:
    """Next frame with ``body``, skipping operations of fast reads (answered) and others."""
    while True:
        frame = next_body(ws, timeout)
        if frame.WhichOneof("body") == body:
            return frame


def backup_result(
    op_id: str,
    *,
    outcome: int = pb.OPERATION_OUTCOME_SUCCEEDED,
    failure: int = pb.BACKUP_FAILURE_NONE,
    snapshot: str = SNAP_1,
    complete: bool = True,
    healthy: bool = True,
    touched: bool = True,
    unreadable: int = 0,
    stale_lock: bool = False,
) -> pb.OperationResult:
    stopped = 1_765_000_000_000
    br = pb.BackupResult(
        snapshot_id=snapshot,
        failure=failure,
        stack_touched=touched,
        stopped_at_unix_ms=stopped if touched else 0,
        started_at_unix_ms=stopped + 20_000 if touched else 0,
        healthy_at_unix_ms=stopped + 25_000 if touched and healthy else 0,
        summary=pb.BackupResticSummary(
            files_new=3,
            total_files_processed=3,
            total_bytes_processed=207,
            data_added=180,
            data_added_packed=150,
            total_duration_s=2.5,
            backup_start="2026-12-10T10:00:00.123456789Z",
            backup_end="2026-12-10T10:00:02.623456789Z",
        ),
        unreadable=[f"/data/volumes/example_pgdata/locked-{i}" for i in range(unreadable)],
        unreadable_count=unreadable,
        restic_exit_code=3 if not complete else 0,
        stale_lock_possible=stale_lock,
        containers=[
            pb.BackupContainerState(
                name="example-db-1", was_running=True, status="running", up=healthy
            ),
            pb.BackupContainerState(
                name="example-app-1", was_running=True, status="running", up=True
            ),
        ],
        complete=complete,
        downtime_ms=25_000 if touched else 0,
        steps=[
            pb.BackupStepEvent(operation_id=op_id, step="prepare", state="done"),
            pb.BackupStepEvent(operation_id=op_id, step="stop", state="done"),
            pb.BackupStepEvent(operation_id=op_id, step="copy", state="done"),
            pb.BackupStepEvent(operation_id=op_id, step="start", state="done"),
            pb.BackupStepEvent(
                operation_id=op_id, step="health", state="done" if healthy else "failed"
            ),
        ],
    )
    return pb.OperationResult(operation_id=op_id, outcome=outcome, backup=br)


def log_lines(op_id: str, start: int, count: int, text: str = "step message") -> pb.Frame:
    return pb.Frame(
        log_lines=pb.LogLines(
            operation_id=op_id,
            lines=[
                pb.LogLine(
                    seq=seq,
                    at_unix_ms=1_765_000_000_000 + seq,
                    level=pb.LOG_LEVEL_INFO,
                    text=f"{text} {seq}",
                )
                for seq in range(start, start + count)
            ],
        )
    )


def manifest_of(tree: dict[str, Any]) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(tree["manifest.json"])
    return value
