"""Helpers for the phase 2 migration tests: two connected nodes announcing the phase 2
operation types, linked to an invented Portainer instance, and a fake agent answering the
migration operations with protobuf results. Every value is invented."""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select, update
from starlette.testclient import WebSocketTestSession

from ferryway_central.db.models import Node, Operation, PortainerInstance, PortainerMatch
from ferryway_central.migration import model as mm
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.security import crypto
from tests.agents import EnrolledNode, channel, connect
from tests.restore_fixtures import FakeAgent, default_answer, ok
from tests.stage6 import FakeRestic, call, resync, runtime_of

ALL_TYPES = sorted(
    mm.AGENT_TYPES
    | {
        "backup",
        "inventory",
        "definition.read",
        "restore.volume.create",
        "restore.data",
        "stack.stop",
        "stack.start",
    }
)
REFS = ("registry.example.test/team/web:2.1", "postgres:18-alpine")


@contextmanager
def session(
    agent: TestClient, node: EnrolledNode, types: list[str] | None = None
) -> Iterator[WebSocketTestSession]:
    """A connection whose Hello announces ``types`` (default: every phase 2 type)."""
    with channel(agent, node.fingerprint) as ws:
        connect(ws, operation_types=ALL_TYPES if types is None else types)
        resync(ws)
        yield ws


def link_portainer(client: TestClient, *node_ids: str) -> UUID:
    """An invented Portainer instance (never reached: the tests use the agent route) with
    the nodes matched to environments 1, 2, ..."""
    runtime = runtime_of(client)
    runtime.portainer.trigger = lambda: None  # type: ignore[union-attr,method-assign]

    async def go() -> UUID:
        from ferryway_central.clock import utcnow

        keys = runtime.keys
        assert keys is not None
        async with runtime.session_factory() as db:
            inst = await db.scalar(select(PortainerInstance))
            if inst is None:
                inst = PortainerInstance(
                    name="portainer-example", url="https://portainer.example.test"
                )
                crypto.seal(keys.db_secrets, inst, "api_key", b"test-only-portainer-key")
                inst.last_ok_at = utcnow()
                db.add(inst)
                await db.flush()
            used = len(
                list(await db.scalars(select(Node.id).where(Node.portainer_instance_id == inst.id)))
            )
            for n, node_id in enumerate(node_ids, start=used + 1):
                await db.execute(
                    update(Node)
                    .where(Node.id == UUID(node_id))
                    .values(
                        portainer_instance_id=inst.id,
                        portainer_endpoint_id=n,
                        portainer_match=PortainerMatch.MATCHED.value,
                    )
                )
            await db.commit()
            return inst.id

    result: UUID = call(client, go)
    return result


def node_types(client: TestClient, node_id: str) -> list[str] | None:
    runtime = runtime_of(client)

    async def go() -> list[str] | None:
        async with runtime.session_factory() as db:
            return await db.scalar(
                select(Node.agent_operation_types).where(Node.id == UUID(node_id))
            )

    result: list[str] | None = call(client, go)
    return result


def snap(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def source_check(op: pb.Operation) -> pb.OperationResult:
    p = op.migration_source_check
    items = [
        pb.MigrationItemSize(
            kind=pb.RESTORE_ITEM_KIND_VOLUME, name=v, bytes=2000, files=3, measured=True
        )
        for v in p.volumes
    ] + [
        pb.MigrationItemSize(
            kind=pb.RESTORE_ITEM_KIND_BIND, name=b, bytes=1000, files=2, measured=True
        )
        for b in p.binds
    ]
    return ok(
        op,
        migration_source_check=pb.MigrationSourceCheckResult(
            failure=pb.MIGRATION_FAILURE_NONE,
            items=items,
            images=[
                pb.MigrationImageFact(
                    reference=r,
                    image_id="sha256:" + snap(r),
                    repo_digests=[f"{r.split(':')[0]}@sha256:{snap('d' + r)}"],
                    size_bytes=10_000,
                    matches_containers=True,
                )
                for r in REFS
            ],
            platform="linux/amd64",
        ),
    )


def arrival_check(
    op: pb.Operation,
    *,
    port_holder: int = pb.MIGRATION_PORT_HOLDER_NONE,
    pullable: bool = True,
    free: int = 50 * 1024**3,
) -> pb.OperationResult:
    p = op.migration_check
    return ok(
        op,
        migration_check=pb.MigrationCheckResult(
            failure=pb.MIGRATION_FAILURE_NONE,
            platform="linux/amd64",
            ports=[pb.MigrationPortState(port=pt, holder=port_holder) for pt in p.ports]
            or [
                pb.MigrationPortState(
                    port=pb.PublishedPort(host_port=8080, protocol="tcp"), holder=port_holder
                )
            ],
            images=[
                pb.MigrationImageState(
                    reference=r,
                    availability=pb.MIGRATION_IMAGE_AVAILABILITY_PULLABLE
                    if pullable
                    else pb.MIGRATION_IMAGE_AVAILABILITY_NOT_PULLABLE,
                    registry_digest="sha256:" + snap("d" + r),
                )
                for r in p.image_refs
            ],
            names=[
                pb.MigrationNameState(
                    kind="project", name=p.project_key, status=pb.MIGRATION_NAME_STATUS_FREE
                )
            ]
            + [
                pb.MigrationNameState(
                    kind="volume",
                    name=v.name,
                    status=pb.MIGRATION_NAME_STATUS_VOLUME_OWN
                    if p.own_migration_ids and v.labels.get(mm.MIGRATION_LABEL)
                    else pb.MIGRATION_NAME_STATUS_FREE,
                    own_migration_id=p.own_migration_ids[0] if p.own_migration_ids else "",
                )
                for v in p.volumes
            ],
            paths=[
                pb.MigrationPathState(path=b, status=pb.MIGRATION_PATH_STATUS_ABSENT)
                for b in p.bind_paths
            ],
            filesystems=[
                pb.MigrationFilesystem(
                    items=[f"{s.kind}:{s.name}" for s in p.space],
                    need_bytes=sum(s.bytes for s in p.space),
                    free_bytes=free,
                    measured=True,
                )
            ],
            host_view=True,
        ),
    )


def copy_answer(op: pb.Operation) -> pb.OperationResult:
    return ok(
        op,
        migration_copy=pb.MigrationCopyResult(
            failure=pb.MIGRATION_FAILURE_NONE,
            copy=pb.BackupResult(
                snapshot_id=snap("copy" + op.operation_id),
                failure=pb.BACKUP_FAILURE_NONE,
                complete=True,
                summary=pb.BackupResticSummary(
                    backup_end="2026-12-16T10:00:00Z", total_bytes_processed=3000
                ),
            ),
        ),
    )


def remove_answer(op: pb.Operation) -> pb.OperationResult:
    p = op.stack_remove
    objects = [
        pb.RemovedObject(kind="volume", name=v, state=pb.REMOVED_STATE_REMOVED) for v in p.volumes
    ]
    if p.stack_key:
        objects.append(
            pb.RemovedObject(kind="container", name="example-app-1", state=pb.REMOVED_STATE_REMOVED)
        )
    return ok(
        op,
        stack_remove=pb.StackRemoveResult(
            failure=pb.MIGRATION_FAILURE_NONE, objects=objects, hold_released=bool(p.stack_key)
        ),
    )


def export_answer(op: pb.Operation) -> pb.OperationResult:
    return ok(
        op,
        image_export=pb.ImageExportResult(
            failure=pb.MIGRATION_FAILURE_NONE,
            images=[
                pb.ImageExported(
                    reference=r,
                    image_id="sha256:" + snap(r),
                    tar_bytes=20_000,
                    sha256=snap("tar" + r),
                    snapshot_id=snap("img" + r + op.operation_id),
                    failure=pb.MIGRATION_FAILURE_NONE,
                )
                for r in op.image_export.references
            ],
        ),
    )


def import_answer(op: pb.Operation) -> pb.OperationResult:
    return ok(
        op,
        image_import=pb.ImageImportResult(
            failure=pb.MIGRATION_FAILURE_NONE,
            images=[
                pb.ImageImported(
                    snapshot_id=i.snapshot_id,
                    references=list(i.references),
                    image_id="sha256:" + snap("new" + i.snapshot_id),
                    loaded=True,
                    failure=pb.MIGRATION_FAILURE_NONE,
                )
                for i in op.image_import.images
            ],
        ),
    )


class MigrationRestic(FakeRestic):
    """With ``honest_node`` it also lists the snapshots an ``image.export`` really wrote: the
    ones made by :func:`export_answer`, tagged as the agent tags them."""

    async def snapshots(self, tags: Any) -> list[dict[str, Any]]:
        found = await super().snapshots(tags)
        op_tag = next((t for t in tags if t.startswith("fw-op=")), None)
        if found or not self.honest_node or op_tag is None or "fw-kind=image" not in tags:
            return found
        assert self.runtime is not None
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, UUID(op_tag[6:]))
        if op is None:
            return []
        return [
            {
                "id": snap("img" + ref + str(op.id)),
                "hostname": str(op.node_id),
                "tags": [f"fw-stack={op.stack_id}", op_tag, "fw-kind=image"],
            }
            for ref in (op.params or {}).get("references") or []
        ]


def recreate_answer(op: pb.Operation) -> pb.OperationResult | None:
    return default_answer(op)


def migration_agent(ws: WebSocketTestSession, answers: dict[str, Any] | None = None) -> FakeAgent:
    a = FakeAgent(ws)
    a.answers.update(
        {
            mm.TYPE_SOURCE_CHECK: source_check,
            mm.TYPE_CHECK: arrival_check,
            mm.TYPE_COPY: copy_answer,
            mm.TYPE_STACK_REMOVE: remove_answer,
            mm.TYPE_IMAGE_EXPORT: export_answer,
            mm.TYPE_IMAGE_IMPORT: import_answer,
        }
    )
    a.answers.update(answers or {})
    return a


__all__ = [
    "ALL_TYPES",
    "MigrationRestic",
    "arrival_check",
    "link_portainer",
    "migration_agent",
    "node_types",
    "session",
    "snap",
]
