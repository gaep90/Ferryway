"""Second destination of a stack (``/api/v1``; phase 3): choose, remove, promote. Every role
reads; an administrator changes it, and promoting needs the name typed again and a code."""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ferryway_central.api.destinations import ADMIN_STEP_UP, _audit, _refused
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import AdminUser, CurrentUser, Db, StepUpCode, require_ready
from ferryway_central.db.models import Stack
from ferryway_central.db.models_destinations import Destination, StackDestination
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy
from ferryway_central.db.models_seconds import StackSecondDestination
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.moves import service as moves
from ferryway_central.seconds import choice

router = APIRouter(tags=["second destination"], dependencies=[Depends(require_ready)])

MISSING_SHOWN = 50


class MissingCopy(BaseModel):
    id: UUID
    created_at: datetime


class SecondDestinationOut(BaseModel):
    destination_id: UUID | None = None
    destination_name: str | None = None
    since: datetime | None = None
    copies: int = 0
    """Live copies of the stack there."""
    missing: int = 0
    missing_copies: list[MissingCopy] = []
    """The newest of the copies that are only on the main destination (at most 50)."""
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_reason: str | None = None
    """Why the last try failed; null after a success."""
    next_try_at: datetime | None = None
    operation_id: UUID | None = None
    """The copy in progress, if any."""


class SecondDestinationIn(Input):
    destination_id: UUID


class ConfirmIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=255)]
    """The name of the stack or destination, typed again."""


async def _stack(db: Db, stack_id: UUID) -> Stack:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise DestinationError("stack not found", code="not_found", status=404)
    return stack


async def _out(db: Db, stack_id: UUID) -> SecondDestinationOut:
    link = await db.get(StackSecondDestination, stack_id)
    dest = await db.get(Destination, link.destination_id) if link else None
    if link is None or dest is None:
        return SecondDestinationOut()
    repo = await moves.repository_of(db, stack_id, dest.id)
    copies = 0
    if repo is not None:
        copies = int(
            await db.scalar(
                select(func.count())
                .select_from(BackupCopy)
                .where(BackupCopy.repository_id == repo.id, BackupCopy.status.in_(LIVE_COPY_STATES))
            )
            or 0
        )
    missing = await choice.missing_there(db, stack_id)
    return SecondDestinationOut(
        destination_id=dest.id,
        destination_name=dest.name,
        since=link.created_at,
        copies=copies,
        missing=len(missing),
        missing_copies=[
            MissingCopy(id=c.id, created_at=c.created_at) for c in missing[:MISSING_SHOWN]
        ],
        last_success_at=link.last_success_at,
        last_failure_at=link.last_failure_at,
        last_reason=link.last_reason,
        next_try_at=link.next_try_at,
        operation_id=await choice.running(db, stack_id),
    )


@router.get("/stacks/{stack_id}/second-destination")
async def get_second(stack_id: UUID, _user: CurrentUser, db: Db) -> SecondDestinationOut:
    await _stack(db, stack_id)
    return await _out(db, stack_id)


@router.put("/stacks/{stack_id}/second-destination")
async def set_second(
    stack_id: UUID, body: SecondDestinationIn, request: Request, admin: AdminUser, db: Db
) -> SecondDestinationOut:
    target, action = f"stack:{stack_id}", "stack.second_destination"
    try:
        stack = await _stack(db, stack_id)
        await choice.choose(db, stack_id, body.destination_id)
    except DestinationError as err:
        await _refused(db, request, admin, action, target, err.code)
        raise
    detail: dict[str, Any] = {"name": stack.name, "destination": str(body.destination_id)}
    await _audit(db, request, admin, action, target, detail)
    await db.commit()
    return await _out(db, stack_id)


@router.delete("/stacks/{stack_id}/second-destination")
async def remove_second(
    stack_id: UUID, request: Request, admin: AdminUser, db: Db
) -> SecondDestinationOut:
    """Its copies stay listed and restorable; ``POST /stacks/{id}/old-copies/delete`` deletes
    them."""
    target, action = f"stack:{stack_id}", "stack.second_destination.remove"
    try:
        stack = await _stack(db, stack_id)
        was = await choice.remove(db, stack_id)
    except DestinationError as err:
        await _refused(db, request, admin, action, target, err.code)
        raise
    detail: dict[str, Any] = {"name": stack.name, "destination": str(was)}
    await _audit(db, request, admin, action, target, detail)
    await db.commit()
    return await _out(db, stack_id)


class PromotedOut(BaseModel):
    operation_id: UUID


@router.post("/stacks/{stack_id}/second-destination/promote", dependencies=ADMIN_STEP_UP)
async def promote_second(
    stack_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
) -> PromotedOut:
    target, action = f"stack:{stack_id}", "stack.second_destination.promote"
    try:
        stack = await _stack(db, stack_id)
        if body.name != stack.name:
            raise DestinationError(
                "type the stack name exactly to confirm", code="name_mismatch", status=422
            )
        op = await choice.promote(db, stack_id, str(admin.id))
    except DestinationError as err:
        await _refused(db, request, admin, action, target, err.code)
        raise
    op_id = op.id
    await step_up.spend(db)
    await _audit(db, request, admin, action, target, {"name": stack.name, "operation": str(op_id)})
    await db.commit()
    return PromotedOut(operation_id=op_id)


class StackLeft(BaseModel):
    stack_id: UUID
    name: str
    code: str


class PromotedAllOut(BaseModel):
    promoted: int
    left: list[StackLeft]
    """Stacks that still have this destination as their main one, and why."""


@router.post("/destinations/{destination_id}/promote-seconds", dependencies=ADMIN_STEP_UP)
async def promote_all(
    destination_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
) -> PromotedAllOut:
    """For a lost destination: every stack that has it as main moves to its second one."""
    target, action = f"destination:{destination_id}", "destination.promote_seconds"
    try:
        dest = await db.get(Destination, destination_id)
        if dest is None:
            raise DestinationError("destination not found", code="not_found", status=404)
        if body.name != dest.name:
            raise DestinationError(
                "type the destination name exactly to confirm", code="name_mismatch", status=422
            )
    except DestinationError as err:
        await _refused(db, request, admin, action, target, err.code)
        raise
    stacks = list(
        await db.execute(
            select(Stack.id, Stack.name)
            .join(StackDestination, StackDestination.stack_id == Stack.id)
            .where(StackDestination.destination_id == destination_id, Stack.deleted_at.is_(None))
            .order_by(Stack.name, Stack.id)
        )
    )
    promoted, left = 0, []
    for stack_id, name in stacks:
        try:
            await choice.promote(db, stack_id, str(admin.id))  # raises before it writes
            await db.flush()
            promoted += 1
        except DestinationError as err:
            left.append(StackLeft(stack_id=stack_id, name=name, code=err.code))
    if promoted:
        await step_up.spend(db)
    detail: dict[str, Any] = {"name": dest.name, "promoted": promoted, "left": len(left)}
    await _audit(db, request, admin, action, target, detail)
    await db.commit()
    return PromotedAllOut(promoted=promoted, left=left)
