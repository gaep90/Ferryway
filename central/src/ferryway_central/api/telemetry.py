"""Optional telemetry (``/api/v1/settings/telemetry``), administrators only."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ferryway_central import audit, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.deps import get_runtime
from ferryway_central.runtime import Runtime
from ferryway_central.telemetry import service

router = APIRouter(tags=["telemetry"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


class TelemetryOut(BaseModel):
    enabled: bool
    receiver: str | None
    """Where the message goes; null: this build has no receiver and it cannot be switched on."""
    message: dict[str, Any]
    """Exactly what is sent. ``installation`` is null while it is off: drawn at the switch-on."""
    last_sent_at: datetime | None


class TelemetryIn(Input):
    enabled: bool


async def _out(db: Db, runtime: Runtime) -> TelemetryOut:
    installation = await settings_store.get(db, service.INSTALLATION)
    return TelemetryOut(
        enabled=installation is not None,
        receiver=service.receiver(runtime),
        message=await service.message(db, installation),
        last_sent_at=await settings_store.get(db, service.LAST_SENT_AT),
    )


@router.get("/settings/telemetry")
async def read(_admin: AdminUser, db: Db, runtime: RuntimeDep) -> TelemetryOut:
    return await _out(db, runtime)


@router.put("/settings/telemetry", dependencies=[Depends(require_admin), Depends(require_step_up)])
async def save(
    body: TelemetryIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
) -> TelemetryOut:
    if body.enabled and service.receiver(runtime) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this build has no telemetry receiver")
    if await service.switch(db, body.enabled):
        await step_up.spend(db)
        await audit.record(
            db,
            action="settings.telemetry",
            actor=admin.id,
            actor_name=admin.username,
            ip=client_ip(request),
            detail={"enabled": body.enabled},
        )
        await db.commit()
    return await _out(db, runtime)
