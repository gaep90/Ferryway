"""Reading, revoking and removing nodes (database side; the API closes the live channel)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.db.models_destinations import GrantEndReason
from ferryway_central.destinations import grants
from ferryway_central.nodes.errors import NodeError


async def live_nodes(db: AsyncSession) -> list[Node]:
    """Nodes not deleted, by name."""
    return list(await db.scalars(select(Node).where(Node.deleted_at.is_(None)).order_by(Node.name)))


async def get_live(db: AsyncSession, node_id: UUID) -> Node:
    """A node that is not deleted, or :class:`NodeError` 404."""
    node = await db.get(Node, node_id)
    if node is None or node.deleted_at is not None:
        raise NodeError("node not found", status=404, code="not_found")
    return node


async def active_certificates(db: AsyncSession, node_ids: list[UUID]) -> dict[UUID, Certificate]:
    """The active certificate of each node that has one."""
    if not node_ids:
        return {}
    rows = await db.scalars(
        select(Certificate).where(
            Certificate.node_id.in_(node_ids),
            Certificate.status == CertificateStatus.ACTIVE.value,
        )
    )
    return {row.node_id: row for row in rows}


def check_confirmation(node: Node, typed: str) -> None:
    """The administrator retyped the node name exactly."""
    if typed != node.name:
        raise NodeError("type the node name exactly to confirm", status=422, code="name_mismatch")


async def revoke(db: AsyncSession, node: Node, now: datetime) -> None:
    """Mark the node and its active or pending certificates revoked and end its data grants
    at once (P3: its next data request is refused). The caller commits, then closes the open
    channel."""
    if node.status == NodeStatus.REVOKED.value:
        raise NodeError("the node is already revoked", status=409, code="already_revoked")
    node.status = NodeStatus.REVOKED.value
    node.revoked_at = now
    node.connected = False
    await db.execute(
        update(Certificate)
        .where(
            Certificate.node_id == node.id,
            Certificate.status.in_(
                [CertificateStatus.ACTIVE.value, CertificateStatus.PENDING.value]
            ),
        )
        .values(status=CertificateStatus.REVOKED.value, revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    for grant in await grants.end_for_node(db, node.id, GrantEndReason.REVOKED, now):
        await audit.record(
            db,
            action="data_grant.end_revoked",
            target=f"node:{node.id}",
            detail={
                "operation": str(grant.operation_id),
                "repository": str(grant.repository_id),
            },
            at=now,
        )
    await db.flush()


async def soft_delete(db: AsyncSession, node: Node, now: datetime) -> None:
    """Remove a revoked node from the interface; its rows stay for the history."""
    if node.status != NodeStatus.REVOKED.value:
        raise NodeError("revoke the node before deleting it", status=409, code="not_revoked")
    node.deleted_at = now
    await db.flush()
