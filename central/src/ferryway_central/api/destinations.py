"""Destinations (``/api/v1/destinations``), repositories (``/api/v1/repositories``) and the
stack's destination (``/api/v1/stacks/{id}/destination``).

Every role reads destinations (parameters, which secrets are set, status, space, last test;
never a secret) and repositories. Adding, changing and removing a destination needs the admin
role and a step-up code (specification; adding too: owner decision of 10 Dec, the form carries
credentials); removing also the typed name, as removing an unreachable destination from the
catalog with its copies (owner decision of 15 Dec). Adding and changing run the add-destination
test first and save nothing unless it passes. Testing, creating a repository and choosing a stack's
destination need the admin role.

Phase 1 accepts only ``primary`` destinations (a second destination is phase 3, owner decision
of 10 Dec); several may exist and each stack uses exactly one.
"""

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update

from ferryway_central import alerts, audit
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
from ferryway_central.db.models import Node, Operation, OperationStatus, Outcome, Role, Stack, User
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_destinations import (
    Destination,
    DestinationKind,
    DestinationRole,
    DestinationStatus,
    Repository,
    StackDestination,
)
from ferryway_central.db.models_maintenance import UnknownSnapshot
from ferryway_central.db.models_operations import (
    OLD_COPY_STATES,
    BackupCopy,
    CopyStatus,
    ResourceLock,
)
from ferryway_central.db.models_restore import Restore
from ferryway_central.db.models_schedules import ScheduleScope
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.destinations import grants, kinds, probe, rclone, repositories, store
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.destinations.supervisor import RcloneSupervisor, set_space
from ferryway_central.moves import service as moves
from ferryway_central.notify import service as notify
from ferryway_central.restores.model import TYPE_RESTORE
from ferryway_central.runtime import Runtime
from ferryway_central.schedule import members
from ferryway_central.seconds import choice as seconds
from ferryway_central.security.keys import KeySet

router = APIRouter(tags=["destinations"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]
ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]
Name = Annotated[str, Field(min_length=1, max_length=64)]
Root = Annotated[str, Field(min_length=1, max_length=255)]


def _tools(runtime: Runtime) -> rclone.Tools:
    return rclone.Tools.of(runtime.settings)


def _supervisor(runtime: Runtime) -> RcloneSupervisor | None:
    sup: RcloneSupervisor | None = getattr(runtime, "destinations", None)
    return sup


@contextlib.asynccontextmanager
async def _no_supervisor() -> AsyncIterator[None]:
    yield


# --- schemas -----------------------------------------------------------------------------


class DestinationOut(BaseModel):
    id: UUID
    name: str
    kind: str
    role: str
    root: str
    enabled: bool
    status: str
    status_since: datetime | None
    last_error: str | None
    process: str
    """rclone process: ``running``, ``starting`` (or restarting) or ``stopped``."""
    params: dict[str, Any]
    secrets_set: dict[str, bool]
    """Which secret fields are stored (values are never returned)."""
    warnings: list[str]
    """``plain_ftp``, ``plain_s3``: credentials and data travel in clear."""
    host_key_fingerprint: str | None
    """SHA-256 fingerprint of the pinned SFTP host key."""
    last_test_at: datetime | None
    last_test_result: dict[str, Any] | None
    space_total: int | None
    space_used: int | None
    space_free: int | None
    space_at: datetime | None
    repository_count: int
    stack_count: int
    created_at: datetime
    updated_at: datetime


def _warnings(row: Destination) -> list[str]:
    out = []
    if row.kind == DestinationKind.FTP and row.params.get("tls") == "none":
        out.append("plain_ftp")
    endpoint = row.params.get("endpoint")
    is_http = isinstance(endpoint, str) and endpoint.lower().startswith("http://")
    if row.kind == DestinationKind.S3 and is_http:
        out.append("plain_s3")
    return out


def _fingerprint(row: Destination) -> str | None:
    key = row.params.get("host_keys") if row.kind == DestinationKind.SFTP else None
    if not isinstance(key, str) or not key:
        return None
    try:
        return kinds.parse_host_key(key)[1]
    except ValueError:
        return None


def _is_admin(user: User) -> bool:
    return user.role == Role.ADMIN.value


def _test_for(user: User, result: dict[str, Any] | None) -> dict[str, Any] | None:
    """The stored test result; for observers without the step messages (server errors with
    host and user names are for administrators only)."""
    if result is None or _is_admin(user):
        return result
    steps = [{**st, "message": None} for st in result.get("steps", []) if isinstance(st, dict)]
    return {**result, "steps": steps}


async def _out(
    db: Db, keys: KeySet, runtime: Runtime, row: Destination, user: User
) -> DestinationOut:
    repos = await db.scalar(
        select(func.count()).select_from(Repository).where(Repository.destination_id == row.id)
    )
    stacks = await db.scalar(
        select(func.count())
        .select_from(StackDestination)
        .join(Stack, Stack.id == StackDestination.stack_id)
        .where(StackDestination.destination_id == row.id, Stack.deleted_at.is_(None))
    )
    sup = _supervisor(runtime)
    return DestinationOut(
        id=row.id,
        name=row.name,
        kind=row.kind,
        role=row.role,
        root=row.root,
        enabled=row.enabled,
        status=row.status,
        status_since=row.status_since,
        last_error=row.last_error if _is_admin(user) else None,
        process=sup.state(row.id) if sup else "stopped",
        params=dict(row.params),
        secrets_set=store.secret_flags(keys, row),
        warnings=_warnings(row),
        host_key_fingerprint=_fingerprint(row),
        last_test_at=row.last_test_at,
        last_test_result=_test_for(user, row.last_test_result),
        space_total=row.space_total,
        space_used=row.space_used,
        space_free=row.space_free,
        space_at=row.space_at,
        repository_count=int(repos or 0),
        stack_count=int(stacks or 0),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class FormIn(Input):
    kind: Literal["local", "nfs", "smb", "sftp", "ftp", "s3"]
    root: Root = kinds.DEFAULT_ROOT
    params: dict[str, Any]
    secrets: dict[str, Any] = Field(default_factory=dict)
    """Write-only."""


class DestinationIn(FormIn):
    name: Name
    role: Literal["primary", "secondary"] = "primary"
    enabled: bool = True


class DestinationPatch(Input):
    name: Name | None = None
    root: Root | None = None
    enabled: bool | None = None
    params: dict[str, Any] | None = None
    """The complete parameters of the destination's kind (the kind cannot change)."""
    secrets: dict[str, Any] | None = None
    """Only the secrets to replace; a field left out keeps its stored value."""


class TestOut(BaseModel):
    ok: bool
    steps: list[dict[str, Any]]
    space: dict[str, Any] | None
    host_key: str | None
    host_key_fingerprint: str | None
    existing_data: bool


def _test_out(result: probe.ProbeResult) -> TestOut:
    return TestOut.model_validate(result.as_dict())


def _test_failed(result: probe.ProbeResult) -> JSONResponse:
    failed = next((s for s in result.steps if not s.ok), None)
    detail = "the destination test failed"
    if failed is not None:
        detail += f" at step {failed.name}: {failed.message or 'failed'}"
    return JSONResponse(
        {"detail": detail, "code": "test_failed", "test": result.as_dict()}, status_code=422
    )


# --- helpers -----------------------------------------------------------------------------


async def _get(db: Db, destination_id: UUID) -> Destination:
    row = await db.get(Destination, destination_id)
    if row is None:
        raise DestinationError("destination not found", code="not_found", status=404)
    return row


async def _get_locked(db: Db, destination_id: UUID) -> Destination:
    """The row as it is now, locked (PostgreSQL) until the commit: another request may have
    changed or removed it since :func:`_get`. Taken after the repositories' row locks."""
    row = await db.scalar(
        select(Destination)
        .where(Destination.id == destination_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise DestinationError("destination not found", code="not_found", status=404)
    return row


async def _name_free(db: Db, name: str, own: UUID | None) -> None:
    other = await db.scalar(select(Destination).where(Destination.name == name))
    if other is not None and other.id != own:
        raise DestinationError("another destination has this name", code="name_taken")


async def _audit(
    db: Db,
    request: Request,
    admin: User,
    action: str,
    target: str | None,
    detail: dict[str, Any],
    outcome: Outcome = Outcome.SUCCESS,
) -> None:
    await audit.record(
        db,
        action=action,
        outcome=outcome,
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail=detail,
    )


async def _refused(
    db: Db, request: Request, admin: User, action: str, target: str | None, code: str
) -> None:
    actor, name = admin.id, admin.username
    await db.rollback()
    await audit.record(
        db,
        action=action,
        outcome=Outcome.FAILURE,
        actor=actor,
        actor_name=name,
        target=target,
        ip=client_ip(request),
        detail={"reason": code},
    )
    await db.commit()


def _require_pinned(s: kinds.Settings) -> None:
    if s.kind == DestinationKind.SFTP and not s.params.get("host_keys"):
        raise DestinationError(
            "run the test and confirm the server's host key before saving",
            code="host_key_required",
            status=422,
        )


def _check_reserved(runtime: Runtime, s: kinds.Settings) -> None:
    """A ``local`` destination folder may not overlap the central's own folders (database and
    keys, rclone sockets, restic cache) in either direction."""
    if s.kind != DestinationKind.LOCAL:
        return
    full = Path(s.params["path"]) / s.root.lstrip("/")
    st = runtime.settings
    own = (st.data_dir, st.rclone_socket_dir, st.restic_cache_dir)
    reserved = [Path(d).absolute() for d in own]
    key_file = Path(st.master_key_file).absolute() if st.master_key_file else None
    if any(full == d or d in full.parents or full in d.parents for d in reserved) or (
        key_file is not None and full in key_file.parents
    ):
        raise DestinationError(
            "this folder overlaps the central's own data; choose another path",
            code="path_reserved",
            status=422,
        )


LOCATION_PARAMS = ("path", "export", "share", "bucket")
"""Parameters that are part of every repository's path: frozen, like the root folder, while
repositories exist."""
CONNECTION_PARAMS = (
    "host", "port", "user", "domain", "endpoint", "region", "provider", "uid", "gid",
)  # fmt: skip
"""Parameters that may point at another server or login folder: while repositories exist, a
change is saved only when a repository still opens there with its stored id."""
SECRET_BOUND_PARAMS = ("host", "port", "endpoint", "tls", "host_keys", "ca_pem")
"""A change of these needs the secrets typed again: stored credentials are never replayed to
another server or over another transport."""


def _changed(a: kinds.Settings, b: kinds.Settings, keys: tuple[str, ...]) -> bool:
    return any(a.params.get(k) != b.params.get(k) for k in keys)


def _record_test(row: Destination, result: probe.ProbeResult) -> None:
    row.last_test_at = utcnow()
    row.last_test_result = result.as_dict()
    if result.ok:
        set_space(row, result.space)


async def _in_use(db: Db, destination_id: UUID) -> None:
    active = await grants.active_on_destination(db, destination_id, utcnow())
    if active:
        ops = sorted({f"{op.type} {op.id}" for _g, op in active})
        raise DestinationError(
            "operations are using this destination (" + ", ".join(ops[:5]) + "); wait for "
            "them to finish: restarting its rclone would fail them",
            code="destination_in_use",
        )


# --- destinations --------------------------------------------------------------------------


@router.get("/destinations")
async def list_destinations(
    user: CurrentUser, db: Db, keys: Keys, runtime: RuntimeDep
) -> list[DestinationOut]:
    rows = list(await db.scalars(select(Destination).order_by(Destination.name)))
    return [await _out(db, keys, runtime, r, user) for r in rows]


class ToolsOut(BaseModel):
    rclone: str | None
    restic: str | None


@router.get("/destinations/tools")
async def tool_versions(_user: CurrentUser, runtime: RuntimeDep) -> ToolsOut:
    """Versions of the rclone and restic programs of the central."""
    sup = _supervisor(runtime)
    if sup is None:
        return ToolsOut(rclone=None, restic=None)
    return ToolsOut.model_validate(await sup.tool_versions())


@router.get("/destinations/{destination_id}")
async def get_destination(
    destination_id: UUID, user: CurrentUser, db: Db, keys: Keys, runtime: RuntimeDep
) -> DestinationOut:
    return await _out(db, keys, runtime, await _get(db, destination_id), user)


@router.post("/destinations/test", dependencies=[Depends(require_admin)])
async def test_form(body: FormIn, db: Db, runtime: RuntimeDep) -> TestOut:
    """Test a form without saving it."""
    s = kinds.validate(body.kind, body.root, body.params, body.secrets)
    _check_reserved(runtime, s)
    await db.commit()
    return _test_out(await probe.probe(_tools(runtime), s))


@router.post(
    "/destinations",
    status_code=201,
    dependencies=[Depends(require_admin)],
    response_model=None,
)
async def create_destination(
    body: DestinationIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> DestinationOut | JSONResponse:
    try:
        if body.role != "primary":
            raise DestinationError(
                "a second destination comes in a later version",
                code="role_not_supported",
                status=422,
            )
        s = kinds.validate(body.kind, body.root, body.params, body.secrets)
        _require_pinned(s)
        _check_reserved(runtime, s)
        await _name_free(db, body.name, None)
        await db.commit()  # no transaction open during the test
    except DestinationError as err:
        await _refused(db, request, admin, "destination.create", None, err.code)
        raise
    result = await probe.probe(_tools(runtime), s)
    if not result.ok:
        await _refused(db, request, admin, "destination.create", None, "test_failed")
        return _test_failed(result)
    row = Destination(name=body.name, role=DestinationRole.PRIMARY.value, enabled=body.enabled)
    store.apply(keys, row, s)
    row.status = (DestinationStatus.OK if body.enabled else DestinationStatus.DISABLED).value
    row.status_since = utcnow()
    _record_test(row, result)
    try:
        await _name_free(db, body.name, None)  # again: another request may have added it
    except DestinationError as err:
        await _refused(db, request, admin, "destination.create", None, err.code)
        raise
    db.add(row)
    await _audit(
        db,
        request,
        admin,
        "destination.create",
        f"destination:{row.id}",
        {"name": row.name, **kinds.summary(s)},
    )
    await db.commit()
    sup = _supervisor(runtime)
    if sup is not None and row.enabled:
        await sup.apply(row.id)
    return await _out(db, keys, runtime, row, admin)


@router.patch(
    "/destinations/{destination_id}",
    dependencies=[Depends(require_admin)],
    response_model=None,
)
async def update_destination(
    destination_id: UUID,
    body: DestinationPatch,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> DestinationOut | JSONResponse:
    target = f"destination:{destination_id}"
    given = body.model_fields_set
    try:
        row = await _get(db, destination_id)
        current = store.settings_of(keys, row)
        if given == {"enabled"} and body.enabled is False:
            # Turning it off checks no stored setting: one that no longer passes (a folder
            # reserved since the central's own folders changed) must not keep it enabled, as
            # "Remove from catalog" needs it disabled first.
            s = current
        else:
            s = kinds.validate(
                row.kind,
                body.root if body.root is not None else row.root,
                body.params if body.params is not None else row.params,
                body.secrets or {},
                stored_secrets=current.secrets,
            )
            _require_pinned(s)
            _check_reserved(runtime, s)
        if _changed(s, current, SECRET_BOUND_PARAMS) and current.secrets:
            # Every stored secret must be typed again: one kept from before would go to the
            # new server (a kind whose secrets are optional validates without them).
            typed = {k for k, v in (body.secrets or {}).items() if v}
            try:
                if not set(k for k, v in current.secrets.items() if v) <= typed:
                    raise DestinationError("missing", code="secrets_required")
                kinds.validate(row.kind, s.root, s.params, body.secrets or {})
            except DestinationError:
                raise DestinationError(
                    "the server or its encryption changed: enter the credentials again",
                    code="secrets_required",
                    status=422,
                ) from None
        if body.name is not None:
            await _name_free(db, body.name, row.id)
        connection_changed = s != current or (body.enabled is True and not row.enabled)
        restart_needed = connection_changed or (
            body.enabled is not None and body.enabled != row.enabled
        )
        known = list(
            await db.scalars(
                select(Repository)
                .where(Repository.destination_id == row.id)
                .order_by(Repository.created_at)
            )
        )
        if known and (s.root != row.root or _changed(s, current, LOCATION_PARAMS)):
            raise DestinationError(
                "the folder cannot change while repositories live under it",
                code="destination_has_repositories",
            )
        sample = next((r for r in known if r.restic_id), None)
        verify = sample if sample and _changed(s, current, CONNECTION_PARAMS) else None
        if restart_needed:
            await _in_use(db, row.id)
        await db.commit()
    except DestinationError as err:
        await _refused(db, request, admin, "destination.update", target, err.code)
        raise
    enabled = body.enabled if body.enabled is not None else row.enabled
    result: probe.ProbeResult | None = None
    if connection_changed and enabled:
        result = await probe.probe(_tools(runtime), s)
        if not result.ok:
            await _refused(db, request, admin, "destination.update", target, "test_failed")
            return _test_failed(result)
    if verify is not None and not await repositories.opens_at(runtime, s, verify):
        code = "repositories_not_found"
        await _refused(db, request, admin, "destination.update", target, code)
        raise DestinationError(
            "the destination's repositories are not found with the new settings; nothing was saved",
            code=code,
        )
    row = await _get_locked(db, destination_id)
    if restart_needed:
        try:
            await _in_use(db, row.id)  # again, after the test
        except DestinationError as err:
            await _refused(db, request, admin, "destination.update", target, err.code)
            raise
    store.apply(keys, row, s)
    if body.name is not None:
        row.name = body.name
    if body.enabled is not None and body.enabled != row.enabled:
        row.enabled = body.enabled
        row.status = (DestinationStatus.OK if body.enabled else DestinationStatus.DISABLED).value
        row.status_since = utcnow()
        row.last_error = None
    if result is not None:
        _record_test(row, result)
    changed = sorted(f for f in given if f != "secrets")
    if body.secrets:
        changed.append("credentials")
    await _audit(
        db, request, admin, "destination.update", target, {"name": row.name, "changed": changed}
    )
    await db.commit()
    sup = _supervisor(runtime)
    if sup is not None and restart_needed:
        await sup.apply(row.id)
    return await _out(db, keys, runtime, row, admin)


class ConfirmIn(Input):
    name: Name
    """The destination name, typed again."""


COPIES_GONE = (CopyStatus.FORGOTTEN.value,)
"""Copy states that no longer stand for anything on the destination: such rows are only
history and go with an emptied repository. Every other state blocks the delete: live copies,
``forget_pending`` (the forget may not have run) and ``missing`` (the repository may answer
again)."""

UNFINISHED = tuple(s.value for s in (*OperationStatus.open(), OperationStatus.UNKNOWN))


async def _copies_left(db: Db, repo_ids: list[UUID]) -> int:
    """Copies and catalog-unknown snapshots (neither removed nor gone, acknowledged or not)
    that may still be on these repositories."""
    if not repo_ids:
        return 0
    copies = await db.scalar(
        select(func.count())
        .select_from(BackupCopy)
        .where(BackupCopy.repository_id.in_(repo_ids), BackupCopy.status.notin_(COPIES_GONE))
    )
    unknown = await db.scalar(
        select(func.count())
        .select_from(UnknownSnapshot)
        .where(
            UnknownSnapshot.repository_id.in_(repo_ids),
            UnknownSnapshot.removed_at.is_(None),
            UnknownSnapshot.gone_at.is_(None),
        )
    )
    return int(copies or 0) + int(unknown or 0)


async def _not_busy(db: Db, destination_id: UUID, repo_ids: list[UUID]) -> None:
    """Refuse while anything may still write to the destination: a destination change from or
    to it, a lock row, a grant or an unfinished operation on its repositories, a started
    restore of one of its copies (also while it waits with its locks released), or the
    central's own maintenance of one of them."""
    busy = "work in progress uses this destination; wait for it to finish"
    for op in await db.scalars(
        select(Operation).where(
            Operation.type == moves.TYPE_CHANGE, Operation.status.in_(moves.OPEN)
        )
    ):
        params = op.params or {}
        ends = {params.get("from_destination_id"), params.get("to_destination_id")}
        if str(destination_id) in ends:
            raise DestinationError(busy, code="destination_in_use")
    if not repo_ids:
        return
    if any(LOCKS.in_maintenance(r) or LOCKS.has_writers(r) for r in repo_ids):
        raise DestinationError(busy, code="destination_in_use")
    locked = await db.scalar(
        select(func.count()).select_from(ResourceLock).where(ResourceLock.resource_id.in_(repo_ids))
    )
    running = await db.scalar(
        select(func.count())
        .select_from(Operation)
        .where(Operation.repository_id.in_(repo_ids), Operation.status.in_(UNFINISHED))
    )
    restoring = await db.scalar(
        select(func.count())
        .select_from(Restore)
        .join(Operation, Operation.id == Restore.operation_id)
        .where(Restore.repository_id.in_(repo_ids), Operation.status.in_(UNFINISHED))
    )
    if locked or running or restoring:
        raise DestinationError(busy, code="destination_in_use")
    await _in_use(db, destination_id)


async def _locked_repositories(db: Db, row: Destination) -> list[UUID]:
    """The destination's repository ids, row-locked (PostgreSQL) as every repository lock
    taker does: a backup, restore or maintenance that takes one of them meanwhile is seen by
    the checks that follow."""
    return list(
        await db.scalars(
            select(Repository.id)
            .where(Repository.destination_id == row.id)
            .order_by(Repository.id)
            .with_for_update()
        )
    )


async def _no_linked_stack(db: Db, row: Destination) -> None:
    stacks = await db.scalar(
        select(func.count())
        .select_from(StackDestination)
        .join(Stack, Stack.id == StackDestination.stack_id)
        .where(StackDestination.destination_id == row.id, Stack.deleted_at.is_(None))
    )
    if await db.scalar(
        select(ScheduleScope.schedule_id).where(ScheduleScope.destination_id == row.id).limit(1)
    ):
        raise DestinationError(
            "a schedule writes to this destination; choose another one for it first",
            code="destination_has_schedules",
        )
    if stacks or await seconds.stacks_using(db, row.id):
        raise DestinationError(
            "stacks use this destination; choose another one for them first",
            code="destination_has_stacks",
        )


async def _remove_repositories(db: Db, repo_ids: list[UUID]) -> None:
    """Remove the repositories' rows: their open alerts are closed as gone (integrity check,
    unknown copies), their copy rows deleted (any state), then the rows themselves. Operations
    keep their row without the link; grants, maintenance state and unknown-snapshot rows go by
    their ``ON DELETE CASCADE``; restores keep their row with ``copy_id`` set to null."""
    if not repo_ids:
        return
    keys = [alerts.repository_key(r) for r in repo_ids]
    for alert in await db.scalars(
        select(Alert).where(
            Alert.status == AlertStatus.OPEN.value,
            or_(Alert.key.in_(keys), *(Alert.key.startswith(k + ":") for k in keys)),
        )
    ):
        await notify.close(db, alert, by=notify.GONE)
    await db.execute(
        update(Operation)
        .where(Operation.repository_id.in_(repo_ids))
        .values(repository_id=None)
        .execution_options(synchronize_session=False)
    )
    await db.execute(delete(BackupCopy).where(BackupCopy.repository_id.in_(repo_ids)))
    await db.execute(delete(Repository).where(Repository.id.in_(repo_ids)))


async def _remove_destination(db: Db, row: Destination, repo_ids: list[UUID]) -> None:
    """The common end of a delete and of a removal from the catalog, after their checks:
    repositories and their copy rows, open alerts about the destination itself (almost full,
    catalog copy and catalog check) closed as gone, links of stacks removed from the catalogue,
    the destination row. The files on the destination are never touched."""
    await _remove_repositories(db, repo_ids)
    keys = (f"destination:{row.id}", alerts.catalog_key(str(row.id)))
    for alert in await db.scalars(
        select(Alert).where(Alert.status == AlertStatus.OPEN.value, Alert.key.in_(keys))
    ):
        await notify.close(db, alert, by=notify.GONE)
    await db.execute(delete(StackDestination).where(StackDestination.destination_id == row.id))
    await db.delete(row)


@router.delete("/destinations/{destination_id}", dependencies=ADMIN_STEP_UP)
async def delete_destination(
    destination_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    target = f"destination:{destination_id}"
    try:
        row = await _get(db, destination_id)
        if body.name != row.name:
            raise DestinationError(
                "type the destination name exactly to confirm", code="name_mismatch", status=422
            )
        repo_ids = await _locked_repositories(db, row)
        left = await _copies_left(db, repo_ids)
        if left:
            # Copies left there by a destination change (or of stacks still on it) stay listed
            # and restorable from it (owner decision of 11 Dec); copies chosen for removal,
            # missing ones and snapshots the catalog does not know are not settled yet.
            raise DestinationError(
                f"{left} copies or snapshots are linked to this destination; move them to "
                "another destination first (copies kept here by a destination change: delete "
                "them from the stack's page, Destination section); a destination that can no "
                "longer be reached can be removed from the catalog instead, once disabled",
                code="destination_has_copies",
            )
        await _no_linked_stack(db, row)
        await _not_busy(db, row.id, repo_ids)
    except DestinationError as err:
        await _refused(db, request, admin, "destination.delete", target, err.code)
        raise
    name = row.name
    # Repositories emptied by moves (or whose copies retention removed) go with it, and with
    # them the history rows of copies that no longer exist (owner decision of 15 Dec);
    # operations keep their row.
    await _remove_destination(db, row, repo_ids)
    await step_up.spend(db)
    await _audit(db, request, admin, "destination.delete", target, {"name": name})
    await db.commit()
    sup = _supervisor(runtime)
    if sup is not None:
        await sup.apply(destination_id)
    return {"id": str(destination_id), "name": name}


class ForgetOut(BaseModel):
    id: UUID
    name: str
    repositories: int
    copies: int
    """Copies forgotten: rows removed from the catalog that were not already forgotten (live,
    missing or chosen for removal); the history rows of forgotten copies go too, uncounted."""
    unknown_snapshots: int


@router.post("/destinations/{destination_id}/forget", dependencies=ADMIN_STEP_UP)
async def forget_destination(
    destination_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
) -> ForgetOut:
    """Remove a disabled destination from the catalog, for one that will not come back (owner
    decisions of 15 and 17 Dec): its copies in any state, the snapshots the catalog does not
    know and its repositories leave Ferryway's lists, then the destination itself, in one step.
    Nothing is read from or written to the destination. Refused while it is enabled, also when
    it is failing: an administrator disables it by hand first. Refused too while a stack in the
    catalogue is linked to it and while work uses it."""
    target = f"destination:{destination_id}"
    try:
        repo_ids = await _locked_repositories(db, await _get(db, destination_id))
        row = await _get_locked(db, destination_id)  # another request may have enabled it
        if body.name != row.name:
            raise DestinationError(
                "type the destination name exactly to confirm", code="name_mismatch", status=422
            )
        if row.enabled:
            raise DestinationError(
                "only a disabled destination can be removed from the catalog: disable it first",
                code="destination_not_disabled",
            )
        await _no_linked_stack(db, row)
        await _not_busy(db, row.id, repo_ids)
    except DestinationError as err:
        await _refused(db, request, admin, "destination.forget", target, err.code)
        raise
    name = row.name
    copies = unknown = 0
    if repo_ids:
        copies = int(
            await db.scalar(
                select(func.count())
                .select_from(BackupCopy)
                .where(
                    BackupCopy.repository_id.in_(repo_ids),
                    BackupCopy.status != CopyStatus.FORGOTTEN.value,
                )
            )
            or 0
        )
        unknown = int(
            await db.scalar(
                select(func.count())
                .select_from(UnknownSnapshot)
                .where(UnknownSnapshot.repository_id.in_(repo_ids))
            )
            or 0
        )
    await _remove_destination(db, row, repo_ids)
    await step_up.spend(db)
    detail = {
        "name": name,
        "repositories": len(repo_ids),
        "copies": copies,
        "unknown_snapshots": unknown,
    }
    await _audit(db, request, admin, "destination.forget", target, detail)
    await db.commit()
    sup = _supervisor(runtime)
    if sup is not None:
        await sup.apply(destination_id)
    return ForgetOut(
        id=destination_id,
        name=name,
        repositories=len(repo_ids),
        copies=copies,
        unknown_snapshots=unknown,
    )


@router.post("/destinations/{destination_id}/test")
async def test_destination(
    destination_id: UUID,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> TestOut:
    target = f"destination:{destination_id}"
    row = await _get(db, destination_id)
    s = store.settings_of(keys, row)
    await db.commit()
    result = await probe.probe(_tools(runtime), s)
    sup = _supervisor(runtime)
    # Stored under the supervisor's state lock: rclone's readiness, observed before, cannot
    # overwrite this result afterwards.
    recording = sup.recording_test(destination_id) if sup is not None else _no_supervisor()
    async with recording:
        row = await _get(db, destination_id)
        _record_test(row, result)
        if row.enabled:
            status = DestinationStatus.OK if result.ok else DestinationStatus.FAILING
            if row.status != status.value:
                row.status = status.value
                row.status_since = utcnow()
            failed = next((st for st in result.steps if not st.ok), None)
            row.last_error = None if result.ok else (failed.message if failed else "test failed")
        await _audit(
            db,
            request,
            admin,
            "destination.test",
            target,
            {"name": row.name, "ok": result.ok},
            Outcome.SUCCESS if result.ok else Outcome.FAILURE,
        )
        await db.commit()
    return _test_out(result)


# --- repositories --------------------------------------------------------------------------


class RepositoryOut(BaseModel):
    id: UUID
    stack_id: UUID
    stack_name: str
    node_name: str | None
    destination_id: UUID
    destination_name: str
    path: str
    status: str
    restic_id: str | None
    repo_version: int | None
    last_check_at: datetime | None
    last_check_result: dict[str, Any] | None
    created_at: datetime


def _check_for(user: User, result: dict[str, Any] | None) -> dict[str, Any] | None:
    """The last check or open result; for observers only whether it passed (restic error
    lines are for administrators)."""
    if result is None or _is_admin(user):
        return result
    return {"ok": result["ok"]} if isinstance(result.get("ok"), bool) else None


async def _repo_out(db: Db, rows: list[Repository], user: User) -> list[RepositoryOut]:
    out = []
    for r in rows:
        stack = await db.get(Stack, r.stack_id)
        dest = await db.get(Destination, r.destination_id)
        node = await db.get(Node, stack.node_id) if stack is not None else None
        out.append(
            RepositoryOut(
                id=r.id,
                stack_id=r.stack_id,
                stack_name=stack.name if stack else "",
                node_name=node.name if node else None,
                destination_id=r.destination_id,
                destination_name=dest.name if dest else "",
                path=r.path,
                status=r.status,
                restic_id=r.restic_id,
                repo_version=r.repo_version,
                last_check_at=r.last_check_at,
                last_check_result=_check_for(user, r.last_check_result),
                created_at=r.created_at,
            )
        )
    return out


@router.get("/repositories")
async def list_repositories(
    user: CurrentUser,
    db: Db,
    destination_id: Annotated[UUID | None, Query()] = None,
    stack_id: Annotated[UUID | None, Query()] = None,
) -> list[RepositoryOut]:
    stmt = select(Repository).order_by(Repository.created_at)
    if destination_id is not None:
        stmt = stmt.where(Repository.destination_id == destination_id)
    if stack_id is not None:
        stmt = stmt.where(Repository.stack_id == stack_id)
    return await _repo_out(db, list(await db.scalars(stmt)), user)


class RepositoryIn(Input):
    stack_id: UUID


class EnsuredOut(BaseModel):
    repository: RepositoryOut
    created: bool
    message: str | None


@router.post("/repositories")
async def create_repository(
    body: RepositoryIn, request: Request, admin: AdminUser, db: Db, runtime: RuntimeDep
) -> EnsuredOut:
    """Open the stack's repository on its destination, creating it when it does not exist."""
    await db.commit()
    try:
        ensured = await repositories.ensure_repository(runtime, body.stack_id)
    except DestinationError as err:
        await _refused(db, request, admin, "repository.create", f"stack:{body.stack_id}", err.code)
        raise
    repo = ensured.repository
    await _audit(
        db,
        request,
        admin,
        "repository.create",
        f"repository:{repo.id}",
        {
            "stack": str(repo.stack_id),
            "destination": str(repo.destination_id),
            "status": repo.status,
            "created": ensured.created,
        },
        Outcome.SUCCESS if repo.status == "ready" else Outcome.FAILURE,
    )
    await db.commit()
    (out,) = await _repo_out(db, [repo], admin)
    return EnsuredOut(repository=out, created=ensured.created, message=ensured.message)


# --- the stack's destination ---------------------------------------------------------------


class StackDestinationOut(BaseModel):
    stack_id: UUID
    destination_id: UUID | None
    destination_name: str | None
    copies: int = 0
    """Live copies of the stack on its current destination: a change then needs a choice
    (move them, or keep them where they are)."""
    change_operation_id: UUID | None = None
    """The destination change in progress, if any."""
    kept_elsewhere: list[dict[str, Any]] = []
    """``{destination_id, destination_name, copies, missing}`` of the stack's copies left on
    other destinations: live ones (still listed and restorable from there) and missing ones.
    An administrator may delete them (``POST /stacks/{id}/old-copies/delete``, owner decision
    of 15 Dec)."""


class StackDestinationIn(Input):
    destination_id: UUID
    keep_copies: bool = False
    """The stack has copies on its current destination: leave them there (owner decision of
    11 Dec). Moving them is ``POST /stacks/{id}/destination/move``."""


class MoveIn(Input):
    destination_id: UUID
    name: Annotated[str, Field(min_length=1, max_length=255)]
    """The stack name, typed again: the copies are removed from the old destination."""


class MoveOut(BaseModel):
    operation_id: UUID


IS_SECOND = "this is the stack's second destination: make it the main one from there"


async def _stack_destination_out(db: Db, stack_id: UUID) -> StackDestinationOut:
    link = await db.get(StackDestination, stack_id)
    dest = await db.get(Destination, link.destination_id) if link else None
    counts: dict[UUID, int] = {}
    missing: dict[UUID, int] = {}
    pending: dict[UUID, int] = {}
    for repo_dest, copy_status, n in await db.execute(
        select(Repository.destination_id, BackupCopy.status, func.count(BackupCopy.id))
        .join(BackupCopy, BackupCopy.repository_id == Repository.id)
        .where(Repository.stack_id == stack_id, BackupCopy.status.in_(OLD_COPY_STATES))
        .group_by(Repository.destination_id, BackupCopy.status)
    ):
        into = {CopyStatus.MISSING.value: missing, CopyStatus.FORGET_PENDING.value: pending}.get(
            copy_status, counts
        )
        into[repo_dest] = into.get(repo_dest, 0) + int(n)
    elsewhere = []
    scheduled = await members.scheduled_destinations(db, stack_id)
    for other_id in sorted(set(counts) | set(missing) | set(pending), key=str):
        if dest is not None and other_id == dest.id:
            continue
        if await seconds.is_second(db, stack_id, other_id):
            continue  # shown as the second destination, not as copies left behind
        other = await db.get(Destination, other_id)
        elsewhere.append(
            {
                "destination_id": str(other_id),
                "destination_name": other.name if other else "",
                # Copies an old-copies deletion that stopped halfway chose for removal are
                # still there: listed with the others, so that the deletion can be asked again.
                "copies": counts.get(other_id, 0) + pending.get(other_id, 0),
                "missing": missing.get(other_id, 0),
                # A schedule still writes there: in use, not left behind.
                "scheduled": other_id in scheduled,
            }
        )
    change = await moves.open_change(db, stack_id)
    return StackDestinationOut(
        stack_id=stack_id,
        destination_id=dest.id if dest else None,
        destination_name=dest.name if dest else None,
        copies=counts.get(dest.id, 0) if dest else 0,
        change_operation_id=change.id if change else None,
        kept_elsewhere=elsewhere,
    )


@router.get("/stacks/{stack_id}/destination")
async def get_stack_destination(stack_id: UUID, _user: CurrentUser, db: Db) -> StackDestinationOut:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise DestinationError("stack not found", code="not_found", status=404)
    return await _stack_destination_out(db, stack_id)


@router.put("/stacks/{stack_id}/destination")
async def set_stack_destination(
    stack_id: UUID, body: StackDestinationIn, request: Request, admin: AdminUser, db: Db
) -> StackDestinationOut:
    """Choose the one destination of a stack. When the stack has copies on its current
    destination the administrator chooses each time (owner decision of 11 Dec): keep them
    there (``keep_copies``, here) or move them (``POST .../destination/move``)."""
    target = f"stack:{stack_id}"
    kept = 0
    source: Repository | None = None
    try:
        stack = await db.get(Stack, stack_id)
        if stack is None or stack.deleted_at is not None:
            raise DestinationError("stack not found", code="not_found", status=404)
        dest = await _get(db, body.destination_id)
        if dest.role != DestinationRole.PRIMARY.value:
            raise DestinationError("not a primary destination", code="role_not_supported")
        # Locked (PostgreSQL): a move's switch locks it too before it re-points the stack.
        link = await db.get(StackDestination, stack_id, with_for_update=True)
        if await seconds.is_second(db, stack_id, dest.id):
            raise DestinationError(IS_SECOND, code="is_second_destination")
        if link is not None and link.destination_id != dest.id:
            if await moves.open_change(db, stack_id) is not None:
                raise DestinationError(
                    "a destination change of this stack is in progress",
                    code="destination_change_running",
                )
            if await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == stack_id,
                    Operation.type == TYPE_RESTORE,
                    Operation.status.in_(UNFINISHED),
                )
            ):
                # A restore of the stack may still take its safety copy on the current
                # destination: changing it now would fail that restore (``destination_changed``).
                raise DestinationError(
                    "a restore of this stack is in progress; change the destination when it has "
                    "finished",
                    code="restore_in_progress",
                )
            from ferryway_central.db.models_migration import FINAL_STATES, StackMigration

            if await db.scalar(
                select(StackMigration.id).where(
                    StackMigration.stack_id == stack_id, StackMigration.state.notin_(FINAL_STATES)
                )
            ):
                # Phase 2: the migration keeps "the same repository" until it is final.
                raise DestinationError(
                    "a migration of this stack is open; change the destination when it has "
                    "finished",
                    code="migration_open",
                )
            source = await moves.repository_of(db, stack_id, link.destination_id)
            kept = len(await moves.live_copies(db, source.id)) if source is not None else 0
            if kept and not body.keep_copies:
                raise DestinationError(
                    "the stack has copies on its current destination; choose whether to move "
                    "them or keep them there",
                    code="stack_has_copies",
                )
            if (
                not body.keep_copies
                and source is not None
                and await moves.backup_in_flight(db, stack_id, source.id)
            ):
                # Its copy would land on the old destination after the change, with no choice
                # made for it (owner decision of 11 Dec: the administrator chooses each time).
                raise DestinationError(
                    "a backup of this stack is writing to its current destination; change the "
                    "destination when it has finished",
                    code="backup_in_progress",
                )
    except DestinationError as err:
        await _refused(db, request, admin, "stack.destination", target, err.code)
        raise
    detail: dict[str, Any] = {"name": stack.name, "destination": dest.name}
    if link is None:
        db.add(StackDestination(stack_id=stack_id, destination_id=dest.id))
    elif link.destination_id != dest.id:
        if kept and source is not None:
            op = await moves.record_keep(
                db,
                stack_id=stack_id,
                from_destination_id=link.destination_id,
                to_destination_id=dest.id,
                repository_id=source.id,
                copies=kept,
                requested_by=str(admin.id),
            )
            detail |= {"copies": "kept", "kept": kept, "operation": str(op.id)}
        link.destination_id = dest.id
        target_repo = await moves.repository_of(db, stack_id, dest.id)
        if target_repo is not None:  # it may have been the second destination before
            await moves.swap_origins(db, target_repo.id)
    await _audit(db, request, admin, "stack.destination", target, detail)
    await db.commit()
    return await _stack_destination_out(db, stack_id)


@router.post("/stacks/{stack_id}/destination/move", status_code=202, dependencies=ADMIN_STEP_UP)
async def move_stack_destination(
    stack_id: UUID,
    body: MoveIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
) -> MoveOut:
    """Move the stack to another destination with its copies (owner decision of 11 Dec):
    copied with restic, verified, then removed from the old destination. Needs a step-up code
    and the stack name typed again (it deletes); runs as a ``destination.change`` operation."""
    target = f"stack:{stack_id}"
    actor, actor_name = admin.id, admin.username
    try:
        service = runtime.destination_changes
        if service is None:
            raise DestinationError("not available", code="unavailable", status=503)
        stack = await db.get(Stack, stack_id)
        if stack is None or stack.deleted_at is not None:
            raise DestinationError("stack not found", code="not_found", status=404)
        if body.name != stack.name:
            raise DestinationError(
                "type the stack name exactly to confirm", code="name_mismatch", status=422
            )
        if await seconds.is_second(db, stack_id, body.destination_id):
            raise DestinationError(IS_SECOND, code="is_second_destination")
        await db.commit()
        op_id = await service.request_move(
            stack_id, body.destination_id, requested_by=str(actor), on_created=step_up.spend
        )
    except DestinationError as err:
        await _refused(db, request, admin, "stack.destination.move", target, err.code)
        raise
    await audit.record(
        db,
        action="stack.destination.move",
        actor=actor,
        actor_name=actor_name,
        target=target,
        ip=client_ip(request),
        detail={"destination": str(body.destination_id), "operation": str(op_id)},
    )
    await db.commit()
    return MoveOut(operation_id=op_id)
