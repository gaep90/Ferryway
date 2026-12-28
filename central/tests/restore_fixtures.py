"""Helpers for the stage 10 restore tests: a copy in the catalog and a fake agent that
answers inventories, definition reads, backups and the restore and stack operations over the
channel. Every value is invented."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.testclient import WebSocketTestSession

from ferryway_central.db.models import DefinitionVersion, Stack
from ferryway_central.db.models_operations import BackupCopy, CopyStatus
from ferryway_central.ids import uuid7
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.agents import Closed, recv, send, wait_until
from tests.stage6 import (
    META,
    READS,
    REPO_ID,
    SNAP_1,
    add_repository,
    backup_result,
    call,
    runtime_of,
)

Answer = Callable[[pb.Operation], pb.OperationResult | None]


def add_copy(
    client: TestClient,
    stack_key: str = "compose:example",
    repo_id: UUID = REPO_ID,
    *,
    definition_only: bool = False,
) -> UUID:
    """A copy of the stack (status ok, manifest with a volume and a bind folder) in the
    stack's repository (``REPO_ID`` unless given). ``definition_only``: a copy of a stack
    with nothing to copy (empty data snapshot, manifest with no item)."""
    runtime = runtime_of(client)

    async def go() -> UUID:
        async with runtime.session_factory() as db:
            stack = await db.scalar(select(Stack).where(Stack.key == stack_key))
            assert stack is not None
            version = await db.scalar(
                select(DefinitionVersion.id)
                .where(DefinitionVersion.stack_id == stack.id)
                .order_by(DefinitionVersion.version.desc())
                .limit(1)
            )
            stack_id, node_id = stack.id, stack.node_id
        await add_repository(runtime, stack_id, repo_id)
        async with runtime.session_factory() as db:
            copy = BackupCopy(
                id=uuid7(),
                stack_id=stack_id,
                repository_id=repo_id,
                node_id=node_id,
                kind="manual",
                data_snapshot_id=SNAP_1,
                meta_snapshot_id=META,
                status=CopyStatus.OK.value,
                complete=True,
                definition_version_id=version,
                definition_only=definition_only,
                manifest={"items": []}
                if definition_only
                else {
                    "items": [
                        {
                            "kind": "volume",
                            "name": "example_pgdata",
                            "regular_files": 3,
                            "regular_file_bytes": 200,
                        },
                        {
                            "kind": "bind",
                            "name": "/srv/example/app/data",
                            "regular_files": 1,
                            "regular_file_bytes": 7,
                        },
                    ]
                },
            )
            db.add(copy)
            await db.commit()
            return copy.id

    result: UUID = call(client, go)
    return result


def ok(op: pb.Operation, **typed: Any) -> pb.OperationResult:
    return pb.OperationResult(
        operation_id=op.operation_id, outcome=pb.OPERATION_OUTCOME_SUCCEEDED, **typed
    )


def default_answer(op: pb.Operation) -> pb.OperationResult | None:
    """Every restore and stack operation succeeds; starts are healthy."""
    t = op.type
    if t == "restore.data.check":
        items = [
            pb.RestoreItemResult(kind=i.kind, source=i.source, target=i.target, was_empty=True)
            for i in op.restore_data_check.items
        ]
        return ok(
            op,
            restore_data_check=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_NONE, items=items),
        )
    if t == "restore.data":
        items = [
            pb.RestoreItemResult(
                kind=i.kind,
                source=i.source,
                target=i.target,
                done=True,
                total_files=3,
                files_restored=3,
            )
            for i in op.restore_data.items
        ]
        return ok(
            op, restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_NONE, items=items)
        )
    if t == "restore.volume.create":
        return ok(
            op,
            restore_volume_create=pb.RestoreVolumeCreateResult(
                failure=pb.RESTORE_FAILURE_NONE, created=True
            ),
        )
    if t == "restore.network.create":
        return ok(
            op,
            restore_network_create=pb.RestoreNetworkCreateResult(
                failure=pb.RESTORE_FAILURE_NONE, created=True
            ),
        )
    if t == "restore.images.check":
        return ok(
            op,
            restore_images_check=pb.RestoreImagesCheckResult(
                failure=pb.RESTORE_FAILURE_NONE,
                images=[
                    pb.RestoreImageStatus(
                        reference="busybox:1.37", state=pb.RESTORE_IMAGE_STATE_PRESENT
                    )
                ],
            ),
        )
    if t == "restore.stack.check":
        return ok(
            op, restore_stack_check=pb.RestoreStackRecreateResult(failure=pb.RESTORE_FAILURE_NONE)
        )
    if t == "restore.stack.recreate":
        return ok(
            op,
            restore_stack_recreate=pb.RestoreStackRecreateResult(
                failure=pb.RESTORE_FAILURE_NONE,
                stack_key="compose:example",
                containers=[
                    pb.RestoreContainerState(name="example-app-1", status="running", up=True)
                ],
            ),
        )
    if t == "stack.stop":
        return ok(
            op,
            stack_stop=pb.StackStopResult(
                failure=pb.STACK_FAILURE_NONE,
                held=True,
                stopped=["example-app-1", "example-db-1"],
                previous_policies=[
                    pb.RestoreContainerPolicy(container="example-app-1", name="unless-stopped"),
                    pb.RestoreContainerPolicy(container="example-db-1", name="always"),
                ],
                stopped_at_unix_ms=1_765_000_000_000,
            ),
        )
    if t == "stack.start":
        return ok(
            op,
            stack_start=pb.StackStartResult(
                failure=pb.STACK_FAILURE_NONE,
                healthy=True,
                hold_released=True,
                started=["example-db-1", "example-app-1"],
                healthy_at_unix_ms=1_765_000_030_000,
                containers=[
                    pb.RestoreContainerState(name="example-app-1", status="running", up=True)
                ],
            ),
        )
    return None


@dataclass
class FakeAgent:
    ws: WebSocketTestSession
    inventory: pb.Inventory = field(default_factory=fx.default_inventory)
    answers: dict[str, Answer] = field(default_factory=dict)
    ops: list[pb.Operation] = field(default_factory=list)
    cancels: list[str] = field(default_factory=list)
    count: int = 0
    backup_snapshot: str = "3" * 64
    reject: set[str] = field(default_factory=set)
    """Operation types refused (``invalid``) instead of accepted: nothing ran."""
    busy: set[str] = field(default_factory=set)
    """Operation types answered ``BUSY``, every time."""
    unaccepted: set[str] = field(default_factory=set)
    """Operation types run without an "accepted" frame (as when it was lost)."""
    reads: dict[str, pb.OperationResult] = field(default_factory=dict)
    """This node's own answer to a definition read, by stack key, instead of ``READS``."""

    def of_type(self, type_: str) -> list[pb.Operation]:
        return [o for o in self.ops if o.type == type_]

    def step(self, timeout: float = 0.05) -> bool:
        try:
            frame = recv(self.ws, timeout)
        except TimeoutError:
            return False
        assert not isinstance(frame, Closed), frame
        body = frame.WhichOneof("body")
        if body == "cancel":
            self.cancels.append(frame.cancel.operation_id)
            return True
        if body != "operation":
            return True
        op = frame.operation
        self.ops.append(op)
        if op.type in self.reject or op.type in self.busy:
            reason = pb.REJECT_REASON_BUSY if op.type in self.busy else pb.REJECT_REASON_INVALID
            send(
                self.ws,
                pb.Frame(
                    operation_rejected=pb.OperationRejected(
                        operation_id=op.operation_id, reason=reason
                    )
                ),
            )
            return True
        if op.type not in self.unaccepted:
            send(
                self.ws,
                pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op.operation_id)),
            )
        if op.type == "inventory":
            self.count += 1
            inv = pb.Inventory()
            inv.CopyFrom(self.inventory)
            inv.operation_id = op.operation_id
            inv.inventory_id = f"inv-r-{op.operation_id[:8]}-{self.count}"
            send(self.ws, pb.Frame(inventory=inv))
            send(
                self.ws,
                pb.Frame(
                    operation_result=pb.OperationResult(
                        operation_id=op.operation_id,
                        outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                        inventory=pb.InventoryResult(inventory_id=inv.inventory_id, chunk_count=1),
                    )
                ),
            )
            return True
        if op.type == "definition.read":
            result = pb.OperationResult()
            key = op.read_definition.stack_key
            result.CopyFrom(self.reads.get(key) or READS[key])
            result.operation_id = op.operation_id
            send(self.ws, pb.Frame(operation_result=result))
            return True
        if op.type == "backup":
            send(
                self.ws,
                pb.Frame(
                    operation_result=backup_result(op.operation_id, snapshot=self.backup_snapshot)
                ),
            )
            return True
        answer = self.answers.get(op.type, default_answer)
        result = answer(op)
        if result is not None:
            result.operation_id = op.operation_id
            self._containers_after(op, result)
            send(self.ws, pb.Frame(operation_result=result))
        return True

    def _containers_after(self, op: pb.Operation, result: pb.OperationResult) -> None:
        """The inventories sent from now on say what the operation did, as a node's do: a stack
        stopped to leave the node is not running there any more (or the central, which asks for
        an inventory at the end of a restore, would rightly stop it again)."""
        if result.outcome != pb.OPERATION_OUTCOME_SUCCEEDED:
            return
        if op.type == "stack.stop" and op.stack_stop.set_restart_policy_no:
            key, state, policy = op.stack_stop.stack_key, "exited", "no"
        elif op.type == "stack.start":
            key, state, policy = op.stack_start.stack_key, "running", "unless-stopped"
        else:
            return
        for stack in self.inventory.stacks:
            if stack.key == key:
                for c in stack.containers:
                    c.state, c.restart_policy = state, policy


def pump(agents: list[FakeAgent], until: Callable[[], bool], timeout: float = 20.0) -> None:
    """Answer the agents' frames until ``until()`` holds."""
    import time

    deadline = time.monotonic() + timeout
    while not until():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        for a in agents:
            while a.step():
                pass


__all__ = ["FakeAgent", "add_copy", "default_answer", "ok", "pump", "wait_until"]
