"""Backups of Portainer's configuration (docs/dev/phase2-portainer-design.md, 2.2 "API").

Every role sees the settings, the destinations and the copies. Changing the settings, taking an
archive and showing its password need the admin role and a step-up code; starting a backup the
admin role. The archive leaves as Portainer encrypted it; its password is derived when asked for,
never stored, audited or logged. Archive and password also answer for an instance that was
removed: that is when they are needed."""

import os
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Annotated, Any, BinaryIO, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.api.portainer import ADMIN_STEP_UP, Keys, RuntimeDep, _refused
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
)
from ferryway_central.db.models import Operation, PortainerInstance
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_portainer_backup import (
    STORED,
    PortainerBackup,
    PortainerBackupSettings,
    PortainerBackupTrigger,
)
from ferryway_central.maintenance.settings import PolicyCounts
from ferryway_central.portainer import backup
from ferryway_central.portainer.backup import PortainerBackups
from ferryway_central.portainer.client import PortainerError
from ferryway_central.recovery import locations

router = APIRouter(
    prefix="/portainer-instances/{instance_id}",
    tags=["portainer"],
    dependencies=[Depends(require_ready)],
)
removed_router = APIRouter(
    prefix="/portainer-backups", tags=["portainer"], dependencies=[Depends(require_ready)]
)
CHUNK = 256 * 1024


def _service(runtime: RuntimeDep) -> PortainerBackups:
    if runtime.portainer_backups is None:
        raise PortainerError("Portainer support is not available", code="unavailable", status=503)
    return runtime.portainer_backups


Service = Annotated[PortainerBackups, Depends(_service)]


class SettingsIn(Input):
    enabled: bool
    at: Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
    """In the installation time zone."""
    weekdays: Annotated[list[Annotated[int, Field(ge=0, le=6)]], Field(min_length=1, max_length=7)]
    """Monday is 0."""
    keep: PolicyCounts


class SettingsOut(BaseModel):
    enabled: bool
    at: str
    weekdays: list[int]
    keep: PolicyCounts

    @classmethod
    def of(cls, row: PortainerBackupSettings) -> "SettingsOut":
        return cls(
            enabled=row.enabled,
            at=row.at,
            weekdays=row.weekdays,
            keep=PolicyCounts.model_validate(row.keep),
        )


class TargetOut(BaseModel):
    destination_id: UUID
    name: str
    last_success_at: datetime | None
    failure_code: str | None
    """Why the last run did not write there; null when it did."""


class DestinationRef(BaseModel):
    destination_id: UUID
    name: str


class CopyOut(BaseModel):
    run_id: UUID
    created_at: datetime
    portainer_version: str | None
    size_bytes: int
    sha256: str
    destinations: list[DestinationRef]
    moved_since: list[str]
    """Stacks that were on another node when the copy was made."""
    status: Literal["ok", "unchecked"]


class BackupsOut(BaseModel):
    settings: SettingsOut
    next_run_at: datetime | None
    running: bool
    targets: list[TargetOut]
    copies: list[CopyOut]


class RemovedOut(BaseModel):
    instance_id: UUID
    instance_name: str
    copies: list[CopyOut]


class RunIn(Input):
    recreate: UUID | None = None
    """The destination whose vanished repository may be started again, empty."""


class RunOut(BaseModel):
    operation_id: UUID


class PasswordOut(BaseModel):
    password: str


async def _instance(db: AsyncSession, instance_id: UUID) -> PortainerInstance:
    row = await db.get(PortainerInstance, instance_id)
    if row is None:
        raise PortainerError("Portainer instance not found", code="not_found", status=404)
    return row


async def _copies(
    db: AsyncSession, instance_id: UUID, rows: Iterable[PortainerBackup]
) -> list[CopyOut]:
    """One entry per run, the newest first (``rows`` ordered from the oldest)."""
    names = dict((i, n) for i, n in await db.execute(select(Destination.id, Destination.name)))
    moved = await backup.moved_since(db, instance_id)
    out: dict[UUID, CopyOut] = {}
    for row in rows:
        if row.run_id is None:
            continue
        if row.run_id not in out:
            out[row.run_id] = CopyOut(
                run_id=row.run_id,
                created_at=row.created_at,
                portainer_version=row.portainer_version,
                size_bytes=row.size_bytes or 0,
                sha256=row.sha256 or "",
                destinations=[],
                moved_since=moved(row.created_at),
                status="unchecked" if row.status == "unchecked" else "ok",
            )
        out[row.run_id].destinations.append(
            DestinationRef(
                destination_id=row.destination_id, name=names.get(row.destination_id, "")
            )
        )
    return list(reversed(out.values()))


def _stored(*where: Any) -> Any:
    return (
        select(PortainerBackup)
        .where(PortainerBackup.status.in_(STORED), *where)
        .order_by(PortainerBackup.created_at, PortainerBackup.id)
    )


@router.get("/backups")
async def get_backups(instance_id: UUID, _user: CurrentUser, db: Db, keys: Keys) -> BackupsOut:
    await _instance(db, instance_id)
    settings = await db.get(PortainerBackupSettings, instance_id)
    if settings is None:  # the schedule writes them at its next tick
        settings = await backup.default_settings(db, instance_id)
    targets = []
    for access in await locations.destinations(db, keys):
        destination_id = UUID(str(access.destination_id))
        targets.append(
            TargetOut(
                destination_id=destination_id,
                name=access.describe(),
                last_success_at=await backup.last_success(db, instance_id, destination_id),
                failure_code=await backup.failure_of(db, instance_id, destination_id),
            )
        )
    copies = await db.scalars(_stored(PortainerBackup.instance_id == instance_id))
    return BackupsOut(
        settings=SettingsOut.of(settings),
        next_run_at=settings.next_run_at,
        running=await backup.open_run(db, instance_id) is not None,
        targets=targets,
        copies=await _copies(db, instance_id, copies),
    )


@removed_router.get("/removed")
async def get_removed(_user: CurrentUser, db: Db) -> list[RemovedOut]:
    """Copies of instances that were removed from Ferryway."""
    by_instance: dict[UUID, list[PortainerBackup]] = {}
    for row in await db.scalars(
        _stored(PortainerBackup.instance_id.not_in(select(PortainerInstance.id)))
    ):
        by_instance.setdefault(row.instance_id, []).append(row)
    out = [
        RemovedOut(
            instance_id=instance_id,
            instance_name=rows[-1].instance_name,
            copies=await _copies(db, instance_id, rows),
        )
        for instance_id, rows in by_instance.items()
    ]
    return sorted(out, key=lambda r: (r.instance_name, r.instance_id))


@router.put("/backup-settings", dependencies=ADMIN_STEP_UP)
async def put_settings(
    instance_id: UUID,
    body: SettingsIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    service: Service,
) -> SettingsOut:
    await _instance(db, instance_id)
    row = await backup.ensure_settings(db, instance_id)
    await backup.change_settings(
        db, row, enabled=body.enabled, at=body.at, weekdays=body.weekdays, keep=body.keep
    )
    await step_up.spend(db)
    await audit.record(
        db,
        action="portainer_backup.settings",
        actor=admin.id,
        actor_name=admin.username,
        target=f"portainer:{instance_id}",
        ip=client_ip(request),
        detail={
            "enabled": row.enabled,
            "at": row.at,
            "weekdays": row.weekdays,
            "keep": body.keep.model_dump(),
        },
    )
    await db.commit()
    service.wake()  # closes the alerts of an instance no longer backed up
    return SettingsOut.of(row)


@router.post("/backups", status_code=202, dependencies=[Depends(require_admin)])
async def back_up_now(
    instance_id: UUID,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Service,
    body: RunIn | None = None,
) -> RunOut:
    ip = client_ip(request)

    async def accepted(session: AsyncSession, op: Operation) -> None:
        await audit.record(
            session,
            action="portainer_backup.run",
            actor=admin.id,
            actor_name=admin.username,
            target=f"portainer:{instance_id}",
            ip=ip,
            detail={"operation": str(op.id)},
        )

    await db.commit()  # the service writes in its own session
    try:
        operation_id = await service.request(
            instance_id,
            PortainerBackupTrigger.MANUAL,
            requested_by=str(admin.id),
            recreate=body.recreate if body is not None else None,
            accepted=accepted,
        )
    except PortainerError as err:
        await _refused(db, request, admin, "portainer_backup.run", f"portainer:{instance_id}", err)
        raise
    return RunOut(operation_id=operation_id)


async def _of_run(db: AsyncSession, instance_id: UUID, run_id: UUID) -> list[PortainerBackup]:
    copies = await backup.stored(db, instance_id, run_id)
    if not copies:
        raise PortainerError("backup not found", code="copy_not_found", status=404)
    return copies


def _content(file: BinaryIO) -> Iterator[bytes]:
    with file:
        while chunk := file.read(CHUNK):
            yield chunk


@router.post("/backups/{run_id}/download", dependencies=ADMIN_STEP_UP)
async def download(
    instance_id: UUID,
    run_id: UUID,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    service: Service,
) -> Response:
    """The archive, read whole and compared with its checksum before the first byte leaves."""
    target = f"portainer:{instance_id}"
    try:
        copies = await _of_run(db, instance_id, run_id)
        await db.commit()  # no transaction open while the destination is read
        file = await service.read(instance_id, copies)
    except PortainerError as err:
        await _refused(db, request, admin, "portainer_backup.download", target, err)
        raise
    try:
        await step_up.spend(db)
        await audit.record(
            db,
            action="portainer_backup.download",
            actor=admin.id,
            actor_name=admin.username,
            target=target,
            ip=client_ip(request),
            detail={"run": str(run_id)},
        )
        await db.commit()
        size = os.fstat(file.fileno()).st_size
    except BaseException:
        file.close()
        raise
    name = f"portainer-backup_{copies[0].created_at:%Y-%m-%d_%H-%M-%S}.tar.gz.encrypted"
    return StreamingResponse(
        _content(file),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(size),
            "Cache-Control": "no-store",
        },
    )


@router.post("/backups/{run_id}/password", dependencies=ADMIN_STEP_UP)
async def show_password(
    instance_id: UUID,
    run_id: UUID,
    request: Request,
    response: Response,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    keys: Keys,
) -> PasswordOut:
    """What Portainer asks for when it restores the archive."""
    target = f"portainer:{instance_id}"
    try:
        await _of_run(db, instance_id, run_id)
    except PortainerError as err:
        await _refused(db, request, admin, "portainer_backup.password", target, err)
        raise
    await step_up.spend(db)
    await audit.record(
        db,
        action="portainer_backup.password",
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail={"run": str(run_id)},
    )
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return PasswordOut(password=keys.portainer_backup_password(instance_id))
