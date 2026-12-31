"""Retention, copies, integrity checks and the maintenance window (``/api/v1``; stage 9).

Every role reads; changes need the admin role. A change that deletes asks for the stack name
typed again (``name``): a policy that would forget a copy the current policy keeps, a copy or an
unknown snapshot deleted by hand, a prune forced on a repository to verify. Deleting a copy or
an unknown snapshot by hand also needs a step-up code (specification, step-up list). Answers and
audit entries hold ids, names, codes and counts only: never a password, a path inside a
snapshot or restic text.
"""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus, Outcome, Stack, User
from ferryway_central.db.models_destinations import (
    Destination,
    Repository,
    RepositoryStatus,
    StackDestination,
)
from ferryway_central.db.models_maintenance import (
    MaintenancePass,
    PassState,
    RepositoryCheckState,
    RetentionPolicyRow,
    UnknownSnapshot,
)
from ferryway_central.db.models_operations import (
    LIVE_COPY_STATES,
    OLD_COPY_STATES,
    BackupCopy,
    CopyStatus,
)
from ferryway_central.deps import get_runtime
from ferryway_central.destinations import grants
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.maintenance import check as checks
from ferryway_central.maintenance import locks as maintenance_locks
from ferryway_central.maintenance import plan as plans
from ferryway_central.maintenance import settings as ms
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance import unknown as unknowns
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.maintenance.prune import NOT_PRUNED
from ferryway_central.maintenance.service import (
    MaintenanceError,
    MaintenanceService,
    old_copies_destination_problem,
)
from ferryway_central.moves import service as moves
from ferryway_central.runtime import Runtime
from ferryway_central.schedule import members
from ferryway_central.seconds import choice as seconds
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["maintenance"], dependencies=[Depends(require_ready)])
UNFINISHED = tuple(s.value for s in (*OperationStatus.open(), OperationStatus.UNKNOWN))
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


def _service(runtime: RuntimeDep) -> MaintenanceService:
    if runtime.maintenance is None:
        raise StackError("maintenance is not available", code="unavailable", status=503)
    return runtime.maintenance


Service = Annotated[MaintenanceService, Depends(_service)]


def _refused(err: MaintenanceError) -> StackError:
    return StackError(str(err), code=err.code, status=err.status)


async def _stack(db: AsyncSession, stack_id: UUID) -> Stack:
    stack = await db.get(Stack, stack_id)
    if stack is None:
        raise StackError("stack not found", status=404, code="not_found")
    return stack


def _typed(name: str | None, stack: Stack) -> None:
    if name is None:
        raise StackError(
            "type the stack name to confirm: copies kept today would be removed",
            status=422,
            code="typed_name_required",
        )
    if name != stack.name:
        raise StackError("type the stack name exactly to confirm", status=422, code="name_mismatch")


async def _audit(
    db: AsyncSession,
    request: Request,
    user: User,
    action: str,
    target: str,
    detail: dict[str, Any],
) -> None:
    await audit.record(
        db,
        action=action,
        actor=user.id,
        actor_name=user.username,
        target=target,
        ip=client_ip(request),
        detail=detail,
    )


# --- retention policy ---------------------------------------------------------------------------


class PolicyOut(BaseModel):
    keep_last: int
    daily: int
    weekly: int
    monthly: int
    yearly: int


class RetentionOut(BaseModel):
    policy: PolicyOut
    source: Literal["stack", "default"]
    default: PolicyOut


def _policy_out(counts: ms.PolicyCounts) -> PolicyOut:
    return PolicyOut(**counts.model_dump())


def _counts(raw: dict[str, Any]) -> ms.PolicyCounts:
    try:
        return ms.PolicyCounts.model_validate(raw)
    except ValidationError:
        raise StackError(
            "each count is a whole number from 0 to 1000, and at least one is above 0",
            status=422,
            code="retention_invalid",
        ) from None


class PolicyIn(Input):
    keep_last: int | None = None
    daily: int | None = None
    weekly: int | None = None
    monthly: int | None = None
    yearly: int | None = None
    use_default: bool = False
    name: Annotated[str | None, Field(max_length=255)] = None
    """The stack name typed again, when the change removes copies kept today."""

    def counts(self) -> dict[str, Any]:
        return self.model_dump(exclude={"use_default", "name"})


@router.get("/stacks/{stack_id}/retention")
async def get_retention(stack_id: UUID, _user: CurrentUser, db: Db) -> RetentionOut:
    await _stack(db, stack_id)
    counts, source = await plans.stack_policy(db, stack_id)
    default = await settings_store.get(db, ms.RETENTION_DEFAULT)
    return RetentionOut(
        policy=_policy_out(counts),
        source="stack" if source == "stack" else "default",
        default=_policy_out(default),
    )


class KeepOut(BaseModel):
    copy_id: UUID
    reasons: list[dict[str, Any]]


class DeferredOut(BaseModel):
    copy_id: UUID
    reason: str


class PreviewOut(BaseModel):
    keep: list[KeepOut]
    forget: list[UUID]
    deferred: list[DeferredOut]
    newly_forgotten: list[UUID]
    """Copies the current policy keeps and this one would forget (typed name needed)."""


class PreviewIn(Input):
    policy: dict[str, Any] | None = None
    use_default: bool = False


async def _preview(
    db: AsyncSession, runtime: Runtime, stack_id: UUID, counts: ms.PolicyCounts
) -> PreviewOut:
    now = utcnow()
    current = await plans.stack_views(db, stack_id, now=now, in_use_of=runtime.copies_in_use)
    wanted = await plans.stack_views(
        db, stack_id, now=now, in_use_of=runtime.copies_in_use, policy=counts
    )
    keep = [KeepOut(copy_id=c, reasons=r) for v in wanted for c, r in v.reasons.items()]
    forget = [c for v in wanted for c in v.forget]
    deferred = [DeferredOut(copy_id=c, reason=r) for v in wanted for c, r in v.deferred]
    kept_now = {c for v in current for c in v.reasons}
    gone = {c for v in wanted for c in v.forget} | {c for v in wanted for c, _r in v.deferred}
    return PreviewOut(
        keep=keep,
        forget=forget,
        deferred=deferred,
        newly_forgotten=sorted(gone & kept_now),
    )


@router.post("/stacks/{stack_id}/retention/preview")
async def preview_retention(
    stack_id: UUID, body: PreviewIn, _admin: AdminUser, db: Db, runtime: RuntimeDep
) -> PreviewOut:
    await _stack(db, stack_id)
    if body.use_default or body.policy is None:
        counts = await settings_store.get(db, ms.RETENTION_DEFAULT)
    else:
        counts = _counts(body.policy)
    return await _preview(db, runtime, stack_id, counts)


@router.put("/stacks/{stack_id}/retention")
async def put_retention(
    stack_id: UUID,
    body: PolicyIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    runtime: RuntimeDep,
) -> RetentionOut:
    """Saves only: the copies go at the next forget of the repository (after the stack's next
    round, in the window, or with "apply now")."""
    stack = await _stack(db, stack_id)
    default = await settings_store.get(db, ms.RETENTION_DEFAULT)
    counts = default if body.use_default else _counts(body.counts())
    preview = await _preview(db, runtime, stack_id, counts)
    stack = await _stack(db, stack_id)
    if preview.newly_forgotten:
        _typed(body.name, stack)
    row = await db.get(RetentionPolicyRow, stack_id)
    if body.use_default:
        if row is not None:
            await db.delete(row)
    else:
        if row is None:
            row = RetentionPolicyRow(stack_id=stack_id, updated_by=str(admin.id))
            db.add(row)
        for key, value in counts.model_dump().items():
            setattr(row, key, value)
        row.updated_at = utcnow()
        row.updated_by = str(admin.id)
    await _audit(
        db,
        request,
        admin,
        "stack.retention",
        f"stack:{stack_id}",
        {
            "use_default": body.use_default,
            **counts.model_dump(),
            "would_forget": len(preview.forget),
        },
    )
    await db.commit()
    return RetentionOut(
        policy=_policy_out(counts),
        source="default" if body.use_default else "stack",
        default=_policy_out(default),
    )


class OperationStarted(BaseModel):
    operation_id: UUID


class RetentionApplied(OperationStarted):
    operation_ids: list[UUID] = []
    """One forget per repository of the stack holding live copies: after a destination change
    that kept the old copies (owner decision of 11 Dec) a stack has copies on several
    destinations. ``operation_id`` is the first one (the stack's current destination when it
    holds copies)."""


async def _stack_repositories(db: AsyncSession, stack_id: UUID) -> list[UUID]:
    """The stack's repositories holding live copies, its current destination's first; when none
    holds any, the current destination's repository (or any repository of the stack)."""
    current = await db.scalar(
        select(Repository.id)
        .join(
            StackDestination,
            and_(
                StackDestination.stack_id == Repository.stack_id,
                StackDestination.destination_id == Repository.destination_id,
            ),
        )
        .where(Repository.stack_id == stack_id)
    )
    with_copies = sorted(
        set(
            await db.scalars(
                select(BackupCopy.repository_id).where(
                    BackupCopy.stack_id == stack_id, BackupCopy.status.in_(LIVE_COPY_STATES)
                )
            )
        ),
        key=lambda r: (r != current, str(r)),
    )
    if with_copies:
        return with_copies
    fallback = current or await db.scalar(
        select(Repository.id).where(Repository.stack_id == stack_id).limit(1)
    )
    if fallback is None:
        raise StackError("this stack has no repository yet", code="no_repository")
    return [fallback]


@router.post("/stacks/{stack_id}/retention/apply", status_code=status.HTTP_202_ACCEPTED)
async def apply_retention(
    stack_id: UUID, request: Request, admin: AdminUser, db: Db, service: Service
) -> RetentionApplied:
    await _stack(db, stack_id)
    repository_ids = await _stack_repositories(db, stack_id)
    await db.commit()
    started: list[UUID] = []
    refused: list[str] = []
    first_error: MaintenanceError | None = None
    for repository_id in repository_ids:
        try:
            job = await service.request_forget(repository_id, str(admin.id), reason="apply")
        except MaintenanceError as err:
            # A busy repository gets its forget at the next maintenance window.
            first_error = first_error or err
            refused.append(str(repository_id))
            continue
        started.append(job.operation_id)
    if not started:
        assert first_error is not None
        raise _refused(first_error) from None
    detail: dict[str, Any] = {"operation": str(started[0])}
    if len(repository_ids) > 1:
        detail["operations"] = [str(o) for o in started]
    if refused:
        detail["refused_repositories"] = refused
    await _audit(db, request, admin, "stack.retention_apply", f"stack:{stack_id}", detail)
    await db.commit()
    return RetentionApplied(operation_id=started[0], operation_ids=started)


class DefaultUse(BaseModel):
    stack_id: UUID
    stack_name: str
    would_forget: int


class DefaultOut(BaseModel):
    policy: PolicyOut
    stacks: list[DefaultUse]


async def _default_users(
    db: AsyncSession, runtime: Runtime, counts: ms.PolicyCounts
) -> list[DefaultUse]:
    own = set(await db.scalars(select(RetentionPolicyRow.stack_id)))
    stacks = list(
        await db.scalars(
            select(Stack)
            .where(Stack.id.in_(select(BackupCopy.stack_id).distinct()))
            .order_by(Stack.name)
        )
    )
    out: list[DefaultUse] = []
    now = utcnow()
    for stack in stacks:
        if stack.id in own:
            continue
        views = await plans.stack_views(
            db, stack.id, now=now, in_use_of=runtime.copies_in_use, policy=counts
        )
        out.append(
            DefaultUse(
                stack_id=stack.id,
                stack_name=stack.name,
                would_forget=sum(len(v.forget) for v in views),
            )
        )
    return out


@router.get("/retention/default")
async def get_default(_user: CurrentUser, db: Db, runtime: RuntimeDep) -> DefaultOut:
    counts = await settings_store.get(db, ms.RETENTION_DEFAULT)
    return DefaultOut(policy=_policy_out(counts), stacks=await _default_users(db, runtime, counts))


class DefaultPreviewIn(Input):
    policy: dict[str, Any]


@router.post("/retention/default/preview")
async def preview_default(
    body: DefaultPreviewIn, _admin: AdminUser, db: Db, runtime: RuntimeDep
) -> DefaultOut:
    counts = _counts(body.policy)
    return DefaultOut(policy=_policy_out(counts), stacks=await _default_users(db, runtime, counts))


class DefaultIn(Input):
    keep_last: int
    daily: int
    weekly: int
    monthly: int
    yearly: int


@router.put("/retention/default")
async def put_default(
    body: DefaultIn, request: Request, admin: AdminUser, db: Db, runtime: RuntimeDep
) -> DefaultOut:
    counts = _counts(body.model_dump())
    users = await _default_users(db, runtime, counts)
    await settings_store.set_value(db, ms.RETENTION_DEFAULT, counts)
    await _audit(
        db,
        request,
        admin,
        "retention.default",
        "settings:retention.default",
        {**counts.model_dump(), "stacks": len(users)},
    )
    await db.commit()
    return DefaultOut(policy=_policy_out(counts), stacks=users)


# --- copies ---------------------------------------------------------------------------------


PIN_NOTE_MAX = 200


class PinIn(Input):
    note: Annotated[str | None, Field(max_length=PIN_NOTE_MAX)] = None


class CopyPinOut(BaseModel):
    id: UUID
    pinned: bool
    pin_note: str | None


async def _copy(db: AsyncSession, copy_id: UUID) -> BackupCopy:
    # Row lock (PostgreSQL): a forget step planning this repository holds its copies until
    # it commits; then the copy may no longer be live (404), never pinned while forgotten.
    copy = await db.get(BackupCopy, copy_id, with_for_update=True)
    if copy is None or copy.status not in LIVE_COPY_STATES:
        raise StackError("copy not found", status=404, code="not_found")
    return copy


@router.post("/copies/{copy_id}/pin")
async def pin_copy(
    copy_id: UUID, body: PinIn, request: Request, admin: AdminUser, db: Db
) -> CopyPinOut:
    copy = await _copy(db, copy_id)
    now = utcnow()
    for place in await seconds.same_backup(db, copy):
        place.pinned = True
        place.pinned_at = now
        place.pinned_by = str(admin.id)
        place.pin_note = unknowns.clean(body.note, limit=PIN_NOTE_MAX) if body.note else None
    await _audit(db, request, admin, "copy.pin", f"copy:{copy_id}", {"stack": str(copy.stack_id)})
    await db.commit()
    return CopyPinOut(id=copy.id, pinned=True, pin_note=copy.pin_note)


@router.post("/copies/{copy_id}/unpin")
async def unpin_copy(copy_id: UUID, request: Request, admin: AdminUser, db: Db) -> CopyPinOut:
    copy = await _copy(db, copy_id)
    for place in await seconds.same_backup(db, copy):
        place.pinned = False
        place.pinned_at = None
        place.pinned_by = None
        place.pin_note = None
    await _audit(db, request, admin, "copy.unpin", f"copy:{copy_id}", {"stack": str(copy.stack_id)})
    await db.commit()
    return CopyPinOut(id=copy.id, pinned=False, pin_note=None)


class NameIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=255)]


@router.delete(
    "/copies/{copy_id}",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_admin), Depends(require_step_up)],
)
async def delete_copy(
    copy_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
    service: Service,
) -> OperationStarted:
    copy = await _copy(db, copy_id)
    stack = await _stack(db, copy.stack_id)
    _typed(body.name, stack)
    views = await plans.stack_views(db, stack.id, now=utcnow(), in_use_of=runtime.copies_in_use)
    view = next((v for v in views if copy_id in v.copies), None)
    reason = plans.protected_reason(view, view.copies[copy_id]) if view else "copy_gone"
    if reason is None and copy.status != "ok":
        reason = "copy_meta_pending"  # its metadata snapshot may still be written
    if reason is not None:
        messages = {
            "copy_pinned": "the copy is pinned: unpin it first",
            "copy_in_use": "a restore is using this copy",
            "copy_protected": (
                "this is the most recent, the last successful or the last copy with data "
                "of the stack"
            ),
            "copy_gone": "the copy no longer exists",
            "copy_meta_pending": "the copy's metadata is still being written; try again later",
        }
        raise StackError(messages[reason], code=reason)
    repository_id = copy.repository_id
    try:  # asked before the code is spent: a refusal leaves it usable
        await service.refuse_if_held(db)
    except MaintenanceError as err:
        raise _refused(err) from None
    # The code is spent before anything is queued: a replayed code queues nothing.
    await step_up.spend(db)
    await db.commit()
    try:
        job = await service.request_forget(
            repository_id, str(admin.id), only={copy_id}, reason="delete"
        )
    except MaintenanceError as err:
        raise _refused(err) from None
    await _audit(
        db,
        request,
        admin,
        "copy.delete",
        f"copy:{copy_id}",
        {"stack": str(stack.id), "operation": str(job.operation_id)},
    )
    await db.commit()
    return OperationStarted(operation_id=job.operation_id)


# --- copies left on an old destination -------------------------------------------------------


class OldCopiesIn(Input):
    destination_id: UUID
    """The old destination: not the stack's current one."""
    name: Annotated[str, Field(min_length=1, max_length=255)]
    """The stack name, typed again."""


async def _repository_busy(db: AsyncSession, repository_id: UUID) -> str | None:
    """``busy`` or ``outcome_unknown`` while anything holds or waits for the repository: the
    central's own work on it (maintenance, a writer), a grant, a lock row, an operation on it
    not finished (a queued forget included) or with an unknown outcome."""
    if LOCKS.in_maintenance(repository_id) or LOCKS.has_writers(repository_id):
        return "busy"
    if await grants.held_on_repository(db, repository_id):
        return "busy"
    problem = await maintenance_locks.repository_problem(db, repository_id, UUID(int=0))
    if problem is not None:
        return problem
    statuses = set(
        await db.scalars(
            select(Operation.status).where(
                Operation.repository_id == repository_id,
                Operation.status.in_(UNFINISHED),
            )
        )
    )
    if OperationStatus.UNKNOWN.value in statuses:
        return "outcome_unknown"
    return "busy" if statuses else None


async def _audit_refused(
    db: AsyncSession, request: Request, user: User, target: str, code: str
) -> None:
    actor, name = user.id, user.username
    await db.rollback()
    await audit.record(
        db,
        action=OLD_COPIES_ACTION,
        outcome=Outcome.FAILURE,
        actor=actor,
        actor_name=name,
        target=target,
        ip=client_ip(request),
        detail={"reason": code},
    )
    await db.commit()


OLD_COPIES_ACTION = "stack.old_copies.delete"


@router.post(
    "/stacks/{stack_id}/old-copies/delete",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_admin), Depends(require_step_up)],
)
async def delete_old_copies(
    stack_id: UUID,
    body: OldCopiesIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
    service: Service,
) -> OperationStarted:
    """Delete the copies a destination change left on an old destination (owner decision of
    15 Dec): retention keeps the newest of them there, so they never go by themselves. Every
    copy of the stack on that destination is forgotten, the protected ones too, then the
    repository is pruned; the destination can then be deleted once nothing else is on it.
    Admin role, the stack name typed again and a step-up code; refused while the repository is
    in use. Runs as a ``forget`` operation (trigger ``old_copies``)."""
    target = f"stack:{stack_id}"
    actor = admin.id
    try:
        stack = await _stack(db, stack_id)
        if stack.deleted_at is not None:
            raise StackError("stack not found", status=404, code="not_found")
        _typed(body.name, stack)
        link = await db.get(StackDestination, stack_id)
        if link is not None and link.destination_id == body.destination_id:
            raise StackError(
                "this is the stack's current destination: its copies there follow retention",
                code="current_destination",
            )
        if await seconds.is_second(db, stack_id, body.destination_id):
            raise StackError(
                "this is the stack's second destination: remove it from the stack first",
                code="second_destination",
            )
        if body.destination_id in await members.scheduled_destinations(db, stack_id):
            raise StackError(
                "a schedule sends the stack's copies to this destination: change it first",
                code="scheduled_destination",
            )
        repo = await moves.repository_of(db, stack_id, body.destination_id)
        rows = (
            list(
                await db.scalars(
                    select(BackupCopy).where(
                        BackupCopy.repository_id == repo.id,
                        # A copy chosen for removal by a run that stopped halfway is still
                        # there: a new run finishes it.
                        BackupCopy.status.in_(OLD_COPY_STATES),
                    )
                )
            )
            if repo is not None
            else []
        )
        if repo is None or not rows:
            raise StackError("the stack has no copies on this destination", code="no_old_copies")
        unreachable = await old_copies_destination_problem(db, repo.id)
        if unreachable is not None:
            # Restic never runs against a disabled or failing destination: such copies leave
            # the catalog with "Remove from catalog" on the destination, once it is disabled.
            raise StackError(
                "the old destination is disabled: enable it, or remove it from the catalog"
                if unreachable == "destination_disabled"
                else "the old destination cannot be reached: try again when it answers, or "
                "disable it first, then remove it from the catalog",
                code=unreachable,
            )
        pinned = sum(1 for c in rows if c.pinned and c.status in LIVE_COPY_STATES)
        if pinned:
            raise StackError(
                f"{pinned} copies on this destination are pinned: unpin them first",
                code="copy_pinned",
            )
        in_use = await runtime.copies_in_use.open_copies(db, repo.id)
        if any(c.id in in_use for c in rows):
            raise StackError("a restore is using a copy on this destination", code="copy_in_use")
        if any(c.status == CopyStatus.META_PENDING.value for c in rows):
            raise StackError(
                "the metadata of a copy on this destination is still being written; try "
                "again later",
                code="copy_meta_pending",
            )
        if await moves.open_change(db, stack_id) is not None:
            raise StackError(
                "a destination change of this stack is in progress",
                code="destination_change_running",
            )
        problem = await _repository_busy(db, repo.id)
        if problem is not None:
            raise StackError(
                "the repository on this destination is in use; try again when the work on it "
                "has finished",
                code="repository_busy" if problem == "busy" else problem,
            )
        try:  # asked before the code is spent: a refusal leaves it usable
            await service.refuse_if_held(db)
        except MaintenanceError as err:
            raise _refused(err) from None
        repository_id, count = repo.id, len(rows)
        await db.commit()
        try:
            # The code is spent in the transaction that creates the operation.
            job = await service.request_old_copies(
                repository_id, str(actor), on_created=step_up.spend
            )
        except MaintenanceError as err:
            raise _refused(err) from None
    except StackError as err:
        await _audit_refused(db, request, admin, target, err.code)
        raise
    await _audit(
        db,
        request,
        admin,
        OLD_COPIES_ACTION,
        target,
        {
            "destination": str(body.destination_id),
            "repository": str(repository_id),
            "copies": count,
            "operation": str(job.operation_id),
        },
    )
    await db.commit()
    return OperationStarted(operation_id=job.operation_id)


# --- repositories ---------------------------------------------------------------------------


class RepositoryMaintenanceOut(BaseModel):
    target: str
    kind: Literal["repository", "catalog"]
    repository_id: UUID | None
    destination_id: UUID
    destination_name: str | None
    stack_id: UUID | None
    stack_name: str | None
    status: str | None
    to_verify: bool
    check_subset_next: int
    subsets_done: int
    check_subsets: int
    last_full_read_at: datetime | None
    last_check_at: datetime | None
    last_check_outcome: str | None
    last_check_detail: dict[str, Any] | None
    last_prune_at: datetime | None
    last_prune_outcome: str | None
    last_prune_detail: dict[str, Any] | None
    last_forget_at: datetime | None
    unknown_open: int


def _safe_detail(detail: dict[str, Any] | None) -> dict[str, Any] | None:
    if not detail:
        return None
    allowed = ("outcome", "reason", "num_errors", "subset", "of", "read_all", "duration_s")
    out = {k: detail[k] for k in allowed if k in detail}
    if isinstance(detail.get("broken_packs"), list):
        out["broken_packs"] = len(detail["broken_packs"])
    return out


async def _maintenance_rows(
    db: AsyncSession, repository_id: UUID | None = None
) -> list[RepositoryMaintenanceOut]:
    of = await settings_store.get(db, ms.CHECK_SUBSETS)
    states = {s.target: s for s in await db.scalars(select(RepositoryCheckState))}
    unknown_counts = dict(
        (r, int(n))
        for r, n in await db.execute(
            select(UnknownSnapshot.repository_id, func.count())
            .where(
                UnknownSnapshot.acknowledged_at.is_(None),
                UnknownSnapshot.removed_at.is_(None),
                UnknownSnapshot.gone_at.is_(None),
            )
            .group_by(UnknownSnapshot.repository_id)
        )
    )
    query = (
        select(Repository, Stack.name, Destination.name)
        .join(Stack, Stack.id == Repository.stack_id)
        .join(Destination, Destination.id == Repository.destination_id)
        .order_by(Destination.name, Stack.name)
    )
    if repository_id is not None:
        query = query.where(Repository.id == repository_id)
    out: list[RepositoryMaintenanceOut] = []
    for repo, stack_name, destination_name in await db.execute(query):
        s = states.get(st.repository_target(repo.id))
        out.append(
            RepositoryMaintenanceOut(
                target=st.repository_target(repo.id),
                kind="repository",
                repository_id=repo.id,
                destination_id=repo.destination_id,
                destination_name=destination_name,
                stack_id=repo.stack_id,
                stack_name=stack_name,
                status=repo.status,
                to_verify=repo.status == RepositoryStatus.CHECK_FAILED.value,
                check_subset_next=s.check_subset_next if s else 1,
                subsets_done=checks.subsets_in_cycle(s) if s else 0,
                check_subsets=of,
                last_full_read_at=s.last_full_read_at if s else None,
                last_check_at=s.last_check_at if s else None,
                last_check_outcome=s.last_check_outcome if s else None,
                last_check_detail=_safe_detail(s.last_check_detail) if s else None,
                last_prune_at=s.last_prune_at if s else None,
                last_prune_outcome=s.last_prune_outcome if s else None,
                last_prune_detail=_safe_detail(s.last_prune_detail) if s else None,
                last_forget_at=s.last_forget_at if s else None,
                unknown_open=unknown_counts.get(repo.id, 0),
            )
        )
    if repository_id is None:
        names = dict((i, n) for i, n in await db.execute(select(Destination.id, Destination.name)))
        for target, s in sorted(states.items()):
            if not target.startswith(st.CATALOG_PREFIX):
                continue
            out.append(
                RepositoryMaintenanceOut(
                    target=target,
                    kind="catalog",
                    repository_id=None,
                    destination_id=s.destination_id,
                    destination_name=names.get(s.destination_id),
                    stack_id=None,
                    stack_name=None,
                    status=None,
                    to_verify=s.last_check_outcome == "errors",
                    check_subset_next=s.check_subset_next,
                    subsets_done=checks.subsets_in_cycle(s),
                    check_subsets=of,
                    last_full_read_at=s.last_full_read_at,
                    last_check_at=s.last_check_at,
                    last_check_outcome=s.last_check_outcome,
                    last_check_detail=_safe_detail(s.last_check_detail),
                    last_prune_at=None,
                    last_prune_outcome=None,
                    last_prune_detail=None,
                    last_forget_at=None,
                    unknown_open=0,
                )
            )
    return out


@router.get("/maintenance/repositories")
async def list_repository_maintenance(_user: CurrentUser, db: Db) -> list[RepositoryMaintenanceOut]:
    return await _maintenance_rows(db)


@router.get("/repositories/{repository_id}/maintenance")
async def repository_maintenance(
    repository_id: UUID, _user: CurrentUser, db: Db
) -> RepositoryMaintenanceOut:
    rows = await _maintenance_rows(db, repository_id)
    if not rows:
        raise StackError("repository not found", status=404, code="not_found")
    return rows[0]


class CheckIn(Input):
    read_all: bool = False


@router.post("/repositories/{repository_id}/check", status_code=status.HTTP_202_ACCEPTED)
async def check_repository(
    repository_id: UUID,
    body: CheckIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Service,
) -> OperationStarted:
    repo = await db.get(Repository, repository_id)
    if repo is None:
        raise StackError("repository not found", status=404, code="not_found")
    await db.commit()
    try:
        job = await service.request_check(repository_id, str(admin.id), read_all=body.read_all)
    except MaintenanceError as err:
        raise _refused(err) from None
    await _audit(
        db,
        request,
        admin,
        "repository.check",
        st.repository_target(repository_id),
        {"operation": str(job.operation_id), "read_all": body.read_all},
    )
    await db.commit()
    return OperationStarted(operation_id=job.operation_id)


class PruneIn(Input):
    force: bool = False
    name: Annotated[str | None, Field(max_length=255)] = None


@router.post("/repositories/{repository_id}/prune", status_code=status.HTTP_202_ACCEPTED)
async def prune_repository(
    repository_id: UUID,
    body: PruneIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Service,
) -> OperationStarted:
    repo = await db.get(Repository, repository_id)
    if repo is None:
        raise StackError("repository not found", status=404, code="not_found")
    if repo.status == RepositoryStatus.CHECK_FAILED.value:
        if not body.force:
            raise StackError(
                "the repository is to verify: prune it only on purpose",
                code="repository_to_verify",
            )
        _typed(body.name, await _stack(db, repo.stack_id))
    elif repo.status in NOT_PRUNED:
        raise StackError("the repository cannot be used", code="repository_not_ready")
    await db.commit()
    try:
        job = await service.request_prune(repository_id, str(admin.id), force=body.force)
    except MaintenanceError as err:
        raise _refused(err) from None
    await _audit(
        db,
        request,
        admin,
        "repository.prune",
        st.repository_target(repository_id),
        {"operation": str(job.operation_id), "forced": body.force},
    )
    await db.commit()
    return OperationStarted(operation_id=job.operation_id)


# --- unknown snapshots ----------------------------------------------------------------------


class UnknownOut(BaseModel):
    id: UUID
    repository_id: UUID
    stack_id: UUID | None
    stack_name: str | None
    snapshot_id: str
    snapshot_time: datetime | None
    hostname: str | None
    tags: list[str]
    paths: list[str]
    first_seen_at: datetime
    last_seen_at: datetime
    state: Literal["open", "acknowledged", "removed", "gone"]
    acknowledged_at: datetime | None
    removed_at: datetime | None
    gone_at: datetime | None


# The SQL form of :func:`_unknown_state` (same precedence: removed, gone, acknowledged).
_UNKNOWN_STATE: dict[str, ColumnElement[bool]] = {
    "removed": UnknownSnapshot.removed_at.is_not(None),
    "gone": and_(UnknownSnapshot.removed_at.is_(None), UnknownSnapshot.gone_at.is_not(None)),
    "acknowledged": and_(
        UnknownSnapshot.removed_at.is_(None),
        UnknownSnapshot.gone_at.is_(None),
        UnknownSnapshot.acknowledged_at.is_not(None),
    ),
    "open": and_(
        UnknownSnapshot.removed_at.is_(None),
        UnknownSnapshot.gone_at.is_(None),
        UnknownSnapshot.acknowledged_at.is_(None),
    ),
}


def _unknown_state(row: UnknownSnapshot) -> Literal["open", "acknowledged", "removed", "gone"]:
    if row.removed_at is not None:
        return "removed"
    if row.gone_at is not None:
        return "gone"
    if row.acknowledged_at is not None:
        return "acknowledged"
    return "open"


def _unknown_out(row: UnknownSnapshot, stack: Stack | None) -> UnknownOut:
    return UnknownOut(
        id=row.id,
        repository_id=row.repository_id,
        stack_id=stack.id if stack else None,
        stack_name=stack.name if stack else None,
        snapshot_id=row.snapshot_id,
        snapshot_time=row.snapshot_time,
        hostname=row.hostname,
        tags=list(row.tags or []),
        paths=list(row.paths or []),
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        state=_unknown_state(row),
        acknowledged_at=row.acknowledged_at,
        removed_at=row.removed_at,
        gone_at=row.gone_at,
    )


@router.get("/unknown-snapshots")
async def list_unknown(
    _user: CurrentUser,
    db: Db,
    repository_id: UUID | None = None,
    state: Annotated[Literal["open", "acknowledged", "removed", "gone"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[UnknownOut]:
    query = (
        select(UnknownSnapshot, Stack)
        .join(Repository, Repository.id == UnknownSnapshot.repository_id)
        .join(Stack, Stack.id == Repository.stack_id)
        .order_by(UnknownSnapshot.first_seen_at.desc())
        .limit(limit)
    )
    if repository_id is not None:
        query = query.where(UnknownSnapshot.repository_id == repository_id)
    if state is not None:
        query = query.where(_UNKNOWN_STATE[state])
    return [_unknown_out(r, s) for r, s in await db.execute(query)]


async def _unknown(db: AsyncSession, unknown_id: UUID) -> tuple[UnknownSnapshot, Stack]:
    row = await db.get(UnknownSnapshot, unknown_id)
    if row is None:
        raise StackError("unknown snapshot not found", status=404, code="not_found")
    repo = await db.get(Repository, row.repository_id)
    assert repo is not None
    return row, await _stack(db, repo.stack_id)


async def _ref(db: AsyncSession, repository_id: UUID) -> TargetRef:
    repo = await db.get(Repository, repository_id)
    assert repo is not None
    destination = await db.get(Destination, repo.destination_id)
    stack = await db.get(Stack, repo.stack_id)
    return TargetRef(
        target=st.repository_target(repository_id),
        destination_id=repo.destination_id,
        destination_name=destination.name if destination else "",
        repository_id=repository_id,
        stack_id=repo.stack_id,
        stack_name=stack.name if stack else None,
    )


@router.post("/unknown-snapshots/{unknown_id}/acknowledge")
async def acknowledge_unknown(
    unknown_id: UUID, request: Request, admin: AdminUser, db: Db, runtime: RuntimeDep
) -> UnknownOut:
    row, stack = await _unknown(db, unknown_id)
    if row.removed_at is None and row.acknowledged_at is None:
        was_open = unknowns.is_open(row)
        row.acknowledged_at = utcnow()
        row.acknowledged_by = str(admin.id)
        if was_open:
            await runtime.maintenance_alerts.unknown_copy_closed(
                db, row.repository_id, row.snapshot_id
            )
        await _audit(
            db,
            request,
            admin,
            "unknown_snapshot.acknowledge",
            st.repository_target(row.repository_id),
            {"unknown_snapshot": str(row.id), "stack": str(stack.id)},
        )
        await db.commit()
    return _unknown_out(row, stack)


@router.delete(
    "/unknown-snapshots/{unknown_id}",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_admin), Depends(require_step_up)],
)
async def delete_unknown(
    unknown_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    service: Service,
) -> OperationStarted:
    """Queues a forget of that one snapshot; the row is marked removed (and its alert closed)
    by the forget step once a fresh listing no longer shows it."""
    row, stack = await _unknown(db, unknown_id)
    _typed(body.name, stack)
    if row.removed_at is not None or row.gone_at is not None:
        raise StackError("the snapshot is already gone", code="snapshot_gone")
    repository_id, snapshot_id = row.repository_id, row.snapshot_id
    try:  # asked before the code is spent: a refusal leaves it usable
        await service.refuse_if_held(db)
    except MaintenanceError as err:
        raise _refused(err) from None
    # The code is spent before anything is queued: a replayed code queues nothing.
    await step_up.spend(db)
    await db.commit()
    try:
        job = await service.request_forget(
            repository_id, str(admin.id), unknown_ids={snapshot_id}, reason="unknown_delete"
        )
    except MaintenanceError as err:
        raise _refused(err) from None
    await _audit(
        db,
        request,
        admin,
        "unknown_snapshot.delete",
        st.repository_target(repository_id),
        {"unknown_snapshot": str(unknown_id), "operation": str(job.operation_id)},
    )
    await db.commit()
    return OperationStarted(operation_id=job.operation_id)


# --- window and passes ----------------------------------------------------------------------


class WindowOut(BaseModel):
    weekday: int
    at: str
    time_zone: str


class PassOut(BaseModel):
    id: UUID
    trigger: str
    state: str
    window_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    deadline_at: datetime | None
    total: int
    done: int
    deferred: int
    failed: int
    skipped: int
    merged_windows: int


class MaintenanceOut(BaseModel):
    window: WindowOut
    next_window_at: datetime
    current_pass: PassOut | None
    passes: list[PassOut]
    counts: dict[str, int]


def _pass_out(row: MaintenancePass) -> PassOut:
    return PassOut(
        id=row.id,
        trigger=row.trigger,
        state=row.state,
        window_at=row.window_at,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        deadline_at=row.deadline_at,
        total=row.total,
        done=row.done,
        deferred=row.deferred,
        failed=row.failed,
        skipped=row.skipped,
        merged_windows=row.merged_windows,
    )


async def _maintenance(db: AsyncSession) -> MaintenanceOut:
    from ferryway_central.maintenance.overview import overview_counts
    from ferryway_central.schedule import ScheduleTimes, next_run_after

    window = await settings_store.get(db, ms.WINDOW)
    zone = await settings_store.get(db, settings_store.TIMEZONE)
    times = ScheduleTimes.parse(window.at, [window.weekday], installation_time_zone=zone)
    passes = list(
        await db.scalars(
            select(MaintenancePass).order_by(MaintenancePass.created_at.desc()).limit(20)
        )
    )
    current = next(
        (
            p
            for p in passes
            if p.state in (PassState.WAITING_FOR_ROUNDS.value, PassState.RUNNING.value)
        ),
        None,
    )
    return MaintenanceOut(
        window=WindowOut(weekday=window.weekday, at=window.at, time_zone=zone),
        next_window_at=next_run_after(times, utcnow()),
        current_pass=_pass_out(current) if current else None,
        passes=[_pass_out(p) for p in passes],
        counts=await overview_counts(db),
    )


@router.get("/maintenance")
async def get_maintenance(_user: CurrentUser, db: Db) -> MaintenanceOut:
    return await _maintenance(db)


class WindowIn(Input):
    weekday: Annotated[int, Field(ge=0, le=6)]
    at: Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


@router.put("/maintenance/window")
async def put_window(body: WindowIn, request: Request, admin: AdminUser, db: Db) -> MaintenanceOut:
    """Recomputes the next time and starts nothing: a new time never fires for an instant
    before the change."""
    window = ms.WindowSetting(weekday=body.weekday, at=body.at)
    await settings_store.set_value(db, ms.WINDOW, window)
    await settings_store.set_value(db, ms.CHECKED_UNTIL, utcnow())
    await _audit(
        db,
        request,
        admin,
        "settings.maintenance_window",
        "settings:maintenance.window",
        {"weekday": body.weekday, "at": body.at},
    )
    await db.commit()
    return await _maintenance(db)


class PassStarted(BaseModel):
    pass_id: UUID


@router.post("/maintenance/run", status_code=status.HTTP_202_ACCEPTED)
async def run_maintenance(
    request: Request, admin: AdminUser, db: Db, service: Service
) -> PassStarted:
    await db.commit()
    try:
        pass_id = await service.run_now(str(admin.id))
    except MaintenanceError as err:
        raise _refused(err) from None
    await _audit(
        db, request, admin, "maintenance.run", f"maintenance_pass:{pass_id}", {"pass": str(pass_id)}
    )
    await db.commit()
    return PassStarted(pass_id=pass_id)
