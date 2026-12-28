"""Automatic restore test (``/api/v1``; phase 3): settings, "test now" and the history of a
stack. Every role reads; an administrator changes the settings and starts a test."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from ferryway_central import audit, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import AdminUser, CurrentUser, Db, client_ip, require_ready
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Node, NodeStatus, Stack, User
from ferryway_central.db.models_restoretest import RestoreTest
from ferryway_central.deps import get_runtime
from ferryway_central.restoretest import settings as ts
from ferryway_central.restoretest.service import RestoreTestService
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["restore tests"], dependencies=[Depends(require_ready)])


def tests(runtime: Annotated[Runtime, Depends(get_runtime)]) -> RestoreTestService:
    if runtime.restore_tests is None:
        raise StackError("restore tests are not available", code="unavailable", status=503)
    return runtime.restore_tests


Tests = Annotated[RestoreTestService, Depends(tests)]


class RestoreTestSettingsIn(Input):
    enabled: bool
    interval_days: Annotated[int, Field(ge=ts.INTERVAL_MIN_DAYS, le=ts.INTERVAL_MAX_DAYS)]
    node_id: UUID | None = None
    """The test node; null: the node of each stack."""


class RestoreTestSettingsOut(BaseModel):
    enabled: bool
    interval_days: int
    node_id: UUID | None
    next_at: datetime | None
    """The maintenance window opening the next automatic test starts from."""
    blocked: str | None
    """Why no stack can be tested now: ``no_stack``, ``no_testable_copy``,
    ``node_not_connected`` or ``agent_outdated``."""


class RestoreTestOut(BaseModel):
    id: UUID
    operation_id: UUID | None
    copy_id: UUID | None
    copy_time: datetime
    node_id: UUID
    node_name: str | None
    requested_by: str
    requested_by_name: str | None
    outcome: str
    reason: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    files: int | None
    bytes: int | None


async def _settings(db: Db, service: RestoreTestService) -> RestoreTestSettingsOut:
    chosen = await service.choose(db)
    return RestoreTestSettingsOut(
        enabled=await settings_store.get(db, ts.ENABLED),
        interval_days=await settings_store.get(db, ts.INTERVAL_DAYS),
        node_id=await settings_store.get(db, ts.NODE_ID),
        next_at=await service.next_at(db, utcnow()),
        blocked=chosen if isinstance(chosen, str) else None,
    )


async def _out(db: Db, rows: list[RestoreTest]) -> list[RestoreTestOut]:
    nodes = {r.node_id for r in rows}
    node_names = {
        i: n for i, n in (await db.execute(select(Node.id, Node.name).where(Node.id.in_(nodes))))
    }
    users = {UUID(r.requested_by) for r in rows if r.requested_by != audit.SYSTEM}
    user_names = {
        str(i): n
        for i, n in (await db.execute(select(User.id, User.username).where(User.id.in_(users))))
    }
    return [
        RestoreTestOut(
            id=r.id,
            operation_id=r.operation_id,
            copy_id=r.copy_id,
            copy_time=r.copy_time,
            node_id=r.node_id,
            node_name=node_names.get(r.node_id),
            requested_by=r.requested_by,
            requested_by_name=(
                audit.SYSTEM if r.requested_by == audit.SYSTEM else user_names.get(r.requested_by)
            ),
            outcome=r.outcome,
            reason=r.reason,
            created_at=r.created_at,
            started_at=r.started_at,
            finished_at=r.finished_at,
            files=r.files,
            bytes=r.bytes,
        )
        for r in rows
    ]


@router.get("/settings/restore-test")
async def get_settings(_user: CurrentUser, db: Db, service: Tests) -> RestoreTestSettingsOut:
    return await _settings(db, service)


@router.put("/settings/restore-test")
async def put_settings(
    body: RestoreTestSettingsIn, request: Request, admin: AdminUser, db: Db, service: Tests
) -> RestoreTestSettingsOut:
    if body.node_id is not None:
        node = await db.get(Node, body.node_id)
        if node is None or node.deleted_at is not None or node.status != NodeStatus.ACTIVE.value:
            raise StackError("this node cannot run tests", status=422, code="node_unknown")
    await settings_store.set_value(db, ts.ENABLED, body.enabled)
    await settings_store.set_value(db, ts.INTERVAL_DAYS, body.interval_days)
    await settings_store.set_value(db, ts.NODE_ID, body.node_id)
    await audit.record(
        db,
        action="settings.restore_test",
        actor=admin.id,
        actor_name=admin.username,
        ip=client_ip(request),
        detail=body.model_dump(mode="json"),
    )
    await db.commit()
    return await _settings(db, service)


async def _stack(db: Db, stack_id: UUID) -> Stack:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise StackError("stack not found", status=404, code="not_found")
    return stack


@router.get("/stacks/{stack_id}/restore-tests")
async def list_tests(
    stack_id: UUID,
    _user: CurrentUser,
    db: Db,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[RestoreTestOut]:
    """Newest first."""
    await _stack(db, stack_id)
    rows = await db.scalars(
        select(RestoreTest)
        .where(RestoreTest.stack_id == stack_id)
        .order_by(RestoreTest.created_at.desc(), RestoreTest.id.desc())
        .limit(limit)
    )
    return await _out(db, list(rows))


@router.post("/stacks/{stack_id}/restore-test", status_code=status.HTTP_202_ACCEPTED)
async def start_test(
    stack_id: UUID, request: Request, admin: AdminUser, db: Db, service: Tests
) -> RestoreTestOut:
    stack = await _stack(db, stack_id)
    await audit.record(
        db,
        action="restore_test.start",
        actor=admin.id,
        actor_name=admin.username,
        target=f"stack:{stack_id}",
        ip=client_ip(request),
    )
    test = await service.request(db, stack, admin.id)
    return (await _out(db, [test]))[0]
