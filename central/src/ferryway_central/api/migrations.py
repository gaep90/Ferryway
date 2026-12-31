"""Migrations (``/api/v1/migrations``, phase 2, docs/dev/phase2-design.md "REST API").

Every role reads migrations (safe fields only: names, paths, ports, sizes, codes); every action
needs the admin role. The switch, "back to the old node", the confirmation, "start on the old
node anyway", "close without cleaning up" and the close of an unknown step also need the typed
stack name (``name``) and a step-up code; "remove what was prepared" needs the name, and the
step-up too after a return. A step-up code is spent, and the action audited, in the
transaction that accepts the request: a refused request spends nothing.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    StepUp,
    client_ip,
    require_ready,
    require_step_up,
)
from ferryway_central.db.models import Role, Stack
from ferryway_central.db.models_migration import FINAL_STATES, StackMigration
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.migration import model as m
from ferryway_central.migration.service import MigrationRefusedError, MigrationService
from ferryway_central.runtime import Runtime
from ferryway_central.security.keys import KeySet
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["migrations"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]


def migrations(runtime: RuntimeDep) -> MigrationService:
    if runtime.migrations is None:
        raise StackError("migrations are not available", code="unavailable", status=503)
    return runtime.migrations


Migrations = Annotated[MigrationService, Depends(migrations)]


class CreateIn(Input):
    stack_id: UUID
    target_node_id: UUID
    images_from: Literal["old_node", "registry"] = "old_node"


class ChoicesIn(Input):
    accepted: list[Annotated[str, Field(max_length=96)]] | None = Field(None, max_length=200)
    macvlan_parents: dict[str, Annotated[str, Field(max_length=32)]] | None = None


class PatchIn(Input):
    choices: ChoicesIn


class NameIn(Input):
    name: str = Field(max_length=255)


class ReturnIn(Input):
    name: str = Field(max_length=255)
    copy_first: bool = True
    arrival_lost: bool = False


class StartOriginIn(Input):
    name: str = Field(max_length=255)
    arrival_lost: bool = False


class RemoveIn(Input):
    name: str = Field(max_length=255)


class Created(BaseModel):
    migration_id: UUID


class Started(BaseModel):
    operation_id: UUID


class Page(BaseModel):
    items: list[dict[str, Any]]
    next_cursor: UUID | None


async def _row(db: AsyncSession, migration_id: UUID) -> StackMigration:
    mig = await db.get(StackMigration, migration_id)
    if mig is None:
        raise MigrationRefusedError("migration not found", code="not_found", status=404)
    return mig


async def _check_name(db: AsyncSession, mig: StackMigration, name: str) -> None:
    stack = await db.get(Stack, mig.stack_id)
    if stack is None or name != stack.name:
        raise MigrationRefusedError(
            "type the stack name exactly to confirm", code="name_mismatch", status=422
        )


def _admin(user: Any) -> bool:
    return bool(user.role == Role.ADMIN.value)


class _Confirm:
    """The accepting transaction's part of an action: spend the step-up code (when one was
    asked for) and write the audit row."""

    def __init__(
        self, request: Request, admin: Any, action: str, step_up: StepUp | None, **detail: Any
    ) -> None:
        self.actor, self.actor_name = admin.id, admin.username
        self.ip = client_ip(request)
        self.action, self.step_up, self.detail = action, step_up, detail

    async def __call__(
        self, tx: AsyncSession, mig: StackMigration | None = None, **more: Any
    ) -> None:
        if self.step_up is not None:
            await self.step_up.spend(tx)
        detail = {**self.detail, **more}
        target = None
        if mig is not None:
            detail["migration"] = str(mig.id)
            target = f"stack:{mig.stack_id}"
        await audit.record(
            tx,
            action=self.action,
            actor=self.actor,
            actor_name=self.actor_name,
            target=target,
            ip=self.ip,
            detail=detail,
        )


# --- reading --------------------------------------------------------------------------------


@router.get("/migrations")
async def list_migrations(
    _user: CurrentUser,
    db: Db,
    service: Migrations,
    stack_id: UUID | None = None,
    open: bool | None = None,
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Page:
    query = select(StackMigration).order_by(StackMigration.id.desc()).limit(limit + 1)
    if stack_id is not None:
        query = query.where(StackMigration.stack_id == stack_id)
    if open is True:
        query = query.where(StackMigration.state.notin_(FINAL_STATES))
    elif open is False:
        query = query.where(StackMigration.state.in_(FINAL_STATES))
    if cursor is not None:
        query = query.where(StackMigration.id < cursor)
    rows = list(await db.scalars(query))
    more = len(rows) > limit
    rows = rows[:limit]
    items = [await service.summary(db, r) for r in rows]
    return Page(items=items, next_cursor=rows[-1].id if more and rows else None)


@router.get("/migrations/targets")
async def targets(_admin: AdminUser, stack_id: UUID, service: Migrations) -> dict[str, Any]:
    return await service.targets(stack_id)


@router.get("/migrations/{migration_id}")
async def get_migration(
    migration_id: UUID, user: CurrentUser, service: Migrations
) -> dict[str, Any]:
    return await service.detail(migration_id, admin=_admin(user))


# --- plan and checks ------------------------------------------------------------------------


@router.post("/migrations", status_code=status.HTTP_201_CREATED)
async def create_migration(
    body: CreateIn, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> Created:
    await db.commit()
    confirm = _Confirm(request, admin, "migration.plan", None)
    mid = await service.create(
        body.stack_id,
        body.target_node_id,
        str(admin.id),
        choices={"accepted": [], "macvlan_parents": {}, "images_from": body.images_from},
        confirm=confirm,
    )
    return Created(migration_id=mid)


@router.patch("/migrations/{migration_id}")
async def patch_migration(
    migration_id: UUID,
    body: PatchIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
) -> dict[str, Any]:
    await _row(db, migration_id)
    await db.commit()
    await service.update_choices(
        migration_id,
        accepted=body.choices.accepted,
        parents=body.choices.macvlan_parents,
        confirm=_Confirm(request, admin, "migration.choices", None),
    )
    return await service.detail(migration_id, admin=_admin(admin))


@router.post("/migrations/{migration_id}/check", status_code=status.HTTP_202_ACCEPTED)
async def check_again(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> dict[str, str]:
    await _row(db, migration_id)
    await db.commit()
    await service.request_checks(migration_id, _Confirm(request, admin, "migration.check", None))
    return {"state": "checking"}


# --- stretches ------------------------------------------------------------------------------


@router.post("/migrations/{migration_id}/precopy", status_code=status.HTTP_202_ACCEPTED)
async def precopy(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> Started:
    mig = await _row(db, migration_id)
    accepted = (mig.choices or {}).get("accepted") or []
    await db.commit()
    confirm = _Confirm(request, admin, "migration.precopy", None, accepted=accepted)
    op_id = await service.start_stretch(
        migration_id, m.TYPE_PRECOPY, str(admin.id), confirm=confirm
    )
    return Started(operation_id=op_id)


@router.post("/migrations/{migration_id}/switch", status_code=status.HTTP_202_ACCEPTED)
async def switch(
    migration_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> Started:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    accepted = (mig.choices or {}).get("accepted") or []
    await db.commit()
    confirm = _Confirm(request, admin, "migration.switch", step_up, accepted=accepted)
    op_id = await service.start_stretch(migration_id, m.TYPE_SWITCH, str(admin.id), confirm=confirm)
    return Started(operation_id=op_id)


@router.post("/migrations/{migration_id}/return", status_code=status.HTTP_202_ACCEPTED)
async def go_back(
    migration_id: UUID,
    body: ReturnIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> Started:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(
        request,
        admin,
        "migration.return",
        step_up,
        copy_first=body.copy_first,
        arrival_lost=body.arrival_lost,
    )
    op_id = await service.start_stretch(
        migration_id,
        m.TYPE_RETURN,
        str(admin.id),
        copy_first=body.copy_first,
        arrival_lost=body.arrival_lost,
        confirm=confirm,
    )
    return Started(operation_id=op_id)


@router.post("/migrations/{migration_id}/start-new", status_code=status.HTTP_202_ACCEPTED)
async def start_new(
    migration_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> Started:
    """Start the stack on the new node again after a return that left it stopped there."""
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.start_new", step_up)
    return Started(
        operation_id=await service.start_new(migration_id, str(admin.id), confirm=confirm)
    )


@router.post("/migrations/{migration_id}/confirm", status_code=status.HTTP_202_ACCEPTED)
async def confirm_migration(
    migration_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> Started:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.confirm", step_up)
    op_id = await service.confirm(migration_id, str(admin.id), confirm=confirm)
    return Started(operation_id=op_id)


@router.post("/migrations/{migration_id}/retry-cleanup", status_code=status.HTTP_202_ACCEPTED)
async def retry_cleanup(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> Started:
    await _row(db, migration_id)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.retry_cleanup", None)
    return Started(operation_id=await service.retry_cleanup(migration_id, str(admin.id), confirm))


@router.post("/migrations/{migration_id}/cancel")
async def cancel(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> dict[str, Any]:
    await _row(db, migration_id)
    await db.commit()
    await service.cancel(migration_id, _Confirm(request, admin, "migration.cancel", None))
    return await service.detail(migration_id, admin=True)


@router.post("/migrations/{migration_id}/portainer-retry", status_code=status.HTTP_202_ACCEPTED)
async def portainer_retry(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> dict[str, str]:
    await _row(db, migration_id)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.portainer_retry", None)
    await service.portainer_retry(migration_id, confirm)
    return {"state": "retrying"}


@router.post("/migrations/{migration_id}/close")
async def close_without_cleanup(
    migration_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> dict[str, Any]:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.close_without_cleanup", step_up)
    await service.close_without_cleanup(migration_id, str(admin.id), confirm=confirm)
    return await service.detail(migration_id, admin=True)


@router.post("/migrations/{migration_id}/start-origin", status_code=status.HTTP_202_ACCEPTED)
async def start_origin(
    migration_id: UUID,
    body: StartOriginIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> Started:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(
        request, admin, "migration.start_origin", step_up, arrival_lost=body.arrival_lost
    )
    return Started(
        operation_id=await service.start_origin(
            migration_id, str(admin.id), confirm=confirm, arrival_lost=body.arrival_lost
        )
    )


@router.post("/migrations/{migration_id}/arrival-stop", status_code=status.HTTP_202_ACCEPTED)
async def arrival_stop(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> Started:
    """ "Retry the stop on the new node" (``rollback_failed``): a stop, so no step-up."""
    await _row(db, migration_id)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.arrival_stop", None)
    return Started(
        operation_id=await service.retry_arrival_stop(migration_id, str(admin.id), confirm)
    )


@router.post("/migrations/{migration_id}/remove-prepared", status_code=status.HTTP_202_ACCEPTED)
async def remove_prepared(
    migration_id: UUID,
    body: RemoveIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> Started:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = None
    if mig.state == "returned":
        step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.remove_prepared", step_up)
    return Started(
        operation_id=await service.remove_prepared(migration_id, str(admin.id), confirm=confirm)
    )


@router.post("/migrations/{migration_id}/retry", status_code=status.HTTP_201_CREATED)
async def retry(
    migration_id: UUID, request: Request, admin: AdminUser, db: Db, service: Migrations
) -> Created:
    await _row(db, migration_id)
    await db.commit()
    confirm = _Confirm(request, admin, "migration.plan", None, retry_of=str(migration_id))
    return Created(migration_id=await service.retry(migration_id, str(admin.id), confirm))


@router.post("/migrations/{migration_id}/children/{operation_id}/close")
async def close_child(
    migration_id: UUID,
    operation_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Migrations,
    keys: Keys,
) -> dict[str, Any]:
    mig = await _row(db, migration_id)
    await _check_name(db, mig, body.name)
    step_up = await require_step_up(request, db, admin, keys)
    await db.commit()
    confirm = _Confirm(
        request, admin, "migration.close_child", step_up, operation=str(operation_id)
    )
    await service.close_unknown_child(migration_id, operation_id, str(admin.id), confirm=confirm)
    return await service.detail(migration_id, admin=True)
