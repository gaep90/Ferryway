"""What the last stop of a remnant says (design point 31), shared by the restore service, which
asks for the stops, and the alert worker, which must notice a stop whose outcome nobody
recorded. Reads only."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Operation, OperationStatus
from ferryway_central.db.models_restore import StackKeyClaim
from ferryway_central.restores import model as m

_ENDED = (
    OperationStatus.FAILED.value,
    OperationStatus.CANCELLED.value,
    OperationStatus.SKIPPED.value,
)


async def last_stop(db: AsyncSession, claim: StackKeyClaim) -> Operation | None:
    """The newest stop asked for this claim (an older claim of the same stack and node, closed
    since, does not count)."""
    for op in await db.scalars(
        select(Operation)
        .where(
            Operation.type == m.TYPE_STACK_STOP,
            Operation.node_id == claim.node_id,
            Operation.stack_id == claim.stack_id,
            Operation.parent_id.is_(None),
        )
        .order_by(Operation.created_at.desc(), Operation.id.desc())
    ):
        if (op.params or {}).get("remnant_claim") == str(claim.id):
            return op
    return None


def withdrawn(op: Operation) -> bool:
    """A stop this central itself never sent: the recovery hold ended it (stage 11: that central
    leaves the stack running and says so), or its claim was closed first."""
    return op.sent_at is None and op.failure_reason in ("central_restarted", "claim_closed")


def not_stopped(op: Operation, now: datetime) -> bool:
    """The stop did not succeed, or its outcome has been unknown for an hour: the stack may be
    running on two nodes."""
    if op.status == OperationStatus.UNKNOWN.value:
        return op.unknown_since is not None and op.unknown_since <= now - m.UNKNOWN_ALERT_AFTER
    return op.status in _ENDED and not withdrawn(op)


def retry_later(op: Operation, now: datetime) -> bool:
    """A stop that ended without success less than an hour ago is not repeated (nor alerted) at
    every inventory. One never sent does not count (its node is back now), unless the node was
    busy the whole time; nor one whose outcome was lost, which waited an hour already."""
    if op.status == OperationStatus.SUCCEEDED.value or op.finished_at is None:
        return False
    if op.failure_reason == m.OUTCOME_LOST:
        return False
    if op.sent_at is None and op.failure_reason != "node_busy":
        return False
    return now - op.finished_at < m.REMNANT_RETRY


__all__ = ["last_stop", "not_stopped", "retry_later", "withdrawn"]
