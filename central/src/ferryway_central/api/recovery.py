"""Catalog copy and recovery API (stage 11).

Setup wizard ("restore an existing installation"; setup code required, wizard lock held):
``GET /setup/restore/kinds``, ``POST /setup/restore/inspect``, ``POST /setup/restore/apply``.
Admin, after setup: ``GET /recovery/catalog``, ``POST /recovery/catalog/copy``,
``GET /recovery/report``, ``POST /recovery/compare``, ``GET /recovery/hold`` and
``POST /recovery/hold/confirm`` (step-up code: the old central is off, the recovery hold ends).

The master key and destination secrets arrive in request bodies only; they never appear in
answers, logs or audit entries. A refused wizard request is audited (``setup.restore_inspect``
or ``setup.restore``, outcome ``failure``, ``reason`` = the error code).
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ferryway_central import agent_endpoint, audit, settings_store
from ferryway_central.api.schemas import Input, Secret
from ferryway_central.api.setup import RuntimeDep, SetupCode
from ferryway_central.auth.deps import (
    AdminUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.db.models import Outcome
from ferryway_central.moves import service as moves
from ferryway_central.recovery import compare, copier, hold, locations, restore
from ferryway_central.recovery.locations import DestinationAccess
from ferryway_central.setup import wizard

log = logging.getLogger(__name__)

router = APIRouter(tags=["recovery"])

Name = Annotated[str, Field(min_length=1, max_length=64)]


class DestinationIn(Input):
    """The stage 5 destination form: kind, plain parameters, secrets, root folder."""

    kind: Name
    params: Annotated[dict[str, Any], Field(max_length=32, default_factory=dict)]
    secrets: Annotated[dict[str, Secret], Field(max_length=16, default_factory=dict)]
    root: Annotated[str, Field(min_length=1, max_length=255)] = locations.DEFAULT_ROOT

    def access(self) -> DestinationAccess:
        return DestinationAccess(
            kind=self.kind, params=self.params, secrets=self.secrets, root=self.root
        )


class RestoreIn(Input):
    master_key: Annotated[str, Field(min_length=1, max_length=256)]
    destination: DestinationIn


class ApplyIn(RestoreIn):
    snapshot_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class KindsOut(BaseModel):
    kinds: list[str]


class CatalogOut(BaseModel):
    snapshot_id: str
    created_at: str
    snapshot_time: str
    schema_revision: str
    ferryway_version: str
    format_version: int
    counts: dict[str, int]
    versions: int
    compatible: bool
    reason: str | None


class ApplyOut(BaseModel):
    mode: Literal["ready"]
    ca_fingerprint: str | None
    report: dict[str, Any]


async def _audited[T](db: Db, request: Request, action: str, step: Callable[[], Awaitable[T]]) -> T:
    try:
        return await step()
    except wizard.WizardError as err:
        await db.rollback()
        await audit.record(
            db,
            action=action,
            outcome=Outcome.FAILURE,
            ip=client_ip(request),
            detail={"reason": err.code},
        )
        await db.commit()
        raise


@router.get("/setup/restore/kinds")
async def restore_kinds() -> KindsOut:
    """Destination kinds the restore wizard can open (no secret: no setup code needed)."""
    return KindsOut(kinds=locations.kinds())


@router.post("/setup/restore/inspect", dependencies=[SetupCode])
async def restore_inspect(body: RestoreIn, request: Request, db: Db) -> CatalogOut:
    info = await _audited(
        db,
        request,
        "setup.restore_inspect",
        lambda: restore.inspect_catalog(body.destination.access(), body.master_key),
    )
    return CatalogOut(**asdict(info))


@router.post("/setup/restore/apply", dependencies=[SetupCode])
async def restore_apply(body: ApplyIn, request: Request, runtime: RuntimeDep, db: Db) -> ApplyOut:
    access = body.destination.access()
    restored = await _audited(
        db,
        request,
        "setup.restore",
        lambda: restore.apply(
            runtime, access, body.master_key, body.snapshot_id, ip=client_ip(request)
        ),
    )
    # From here on the installation is restored and the setup code no longer works: a failure
    # below is logged and reported, never answered as an error.
    try:  # stage 11 (Resolved 22): work open in the catalog was the old central's. Restores
        # end with no step on the nodes, unsent children are never sent, open maintenance
        # ends as at a restart (no lock removal while held). Before the agents can connect.
        if runtime.restores is not None:
            await runtime.restores.recover()
            closed = await runtime.restores.close_inherited()
            if closed:
                log.warning("%d restores of the catalog were open: closed, nothing sent", closed)
        if runtime.restore_tests is not None:
            await runtime.restore_tests.recover()
        if runtime.agent_updates is not None:
            await runtime.agent_updates.recover()
        if runtime.second_copies is not None:
            await runtime.second_copies.recover()
        if runtime.maintenance is not None:
            await runtime.maintenance.recover()
    except Exception:
        log.exception("could not close the restored open restores and maintenance")
    try:  # destination changes open in the catalog are the old central's (owner decision of
        # 11 Dec, recovery hold): closed with no step on the repositories, never resumed
        closed, _ = await moves.close_inherited(runtime.session_factory)
        if closed:
            log.warning("%d destination changes of the catalog were open: closed", closed)
    except Exception:
        log.exception("could not close the restored open destination changes")
    try:  # the agent port gets a certificate from the restored CA: agents reconnect
        await agent_endpoint.refresh(runtime)
    except Exception:
        log.exception("could not write the agent port certificate; it is retried every hour")
    try:  # the destinations' rclone processes: the setup mode started none (no keys)
        if runtime.destinations is not None:
            await runtime.destinations.start()
    except Exception:
        log.exception("could not start the destinations' rclone processes")
    try:  # restored backups that were open: sent/running become unknown, pending ones
        # give their locks back (a restored lock would block the node's queue for good)
        if runtime.backups is not None:
            await runtime.backups.recover()
    except Exception:
        log.exception("could not mark the restored open backups as unknown")
    try:
        if runtime.ops is not None:
            reopened = await runtime.ops.recover()
            if reopened:
                log.warning("%d operations of the catalog were open: state unknown", reopened)
        if runtime.portainer is not None:
            runtime.portainer.trigger()
    except Exception:
        log.exception("could not mark the restored open operations as unknown")
    catalog_created_at = restored.catalog.created_at.isoformat()
    try:
        async with runtime.session_factory() as session:
            accesses = await locations.destinations(session, restored.keyset) or [access]
            report = await compare.run_comparison(
                session,
                restored.keyset,
                accesses,
                catalog_snapshot=restored.snapshot.id,
                catalog_created_at=catalog_created_at,
            )
            await session.commit()
    except Exception:
        log.exception("the comparison of the catalog with the destinations failed")
        report = compare.build_report(
            None,
            [compare.DestinationProbe(None, access.describe(), checked=False)],
            catalog_snapshot=restored.snapshot.id,
            catalog_created_at=catalog_created_at,
        )
    return ApplyOut(mode="ready", ca_fingerprint=restored.ca_fingerprint, report=report)


# --- admin ---------------------------------------------------------------------------------

admin = APIRouter(prefix="/recovery", dependencies=[Depends(require_ready), Depends(require_admin)])


class CopyStateOut(BaseModel):
    state: dict[str, Any]
    pending: bool
    keep: int


@admin.get("/catalog")
async def catalog_state(runtime: RuntimeDep, db: Db) -> CopyStateOut:
    state = await settings_store.get(db, copier.CATALOG_STATE)
    pending = runtime.catalog.pending if runtime.catalog is not None else False
    return CopyStateOut(state=state, pending=pending, keep=copier.KEEP)


class CopyResultOut(BaseModel):
    key: str
    label: str
    ok: bool
    skipped: bool
    snapshot_id: str | None
    error: str | None
    code: str | None


class CopyOut(BaseModel):
    results: list[CopyResultOut]


class CopyIn(Input):
    recreate: Annotated[str | None, Field(min_length=1, max_length=256)] = None
    """Key of the one destination whose vanished catalog copy may be started again."""


@admin.post("/catalog/copy")
async def catalog_copy(
    request: Request, runtime: RuntimeDep, user: AdminUser, db: Db, body: CopyIn | None = None
) -> CopyOut:
    recreate = body.recreate if body is not None else None
    if runtime.catalog is None:
        raise restore.RecoveryError(
            "the catalog copy is not running", status=503, code="catalog_unavailable"
        )
    if await runtime.recovery_hold.held(db):
        raise restore.RecoveryError(hold.MESSAGE, code=hold.REASON)
    await audit.record(
        db,
        action="catalog.copy_request",
        actor=user.id,
        actor_name=user.username,
        ip=client_ip(request),
        detail={"recreate": recreate} if recreate else None,
    )
    await db.commit()
    results = await runtime.catalog.copy_now("manual", recreate=recreate)
    return CopyOut(results=[CopyResultOut(**asdict(r)) for r in results])


class ReportOut(BaseModel):
    report: dict[str, Any] | None


@admin.get("/report")
async def last_report(db: Db) -> ReportOut:
    return ReportOut(report=await settings_store.get(db, compare.REPORT))


@admin.post("/compare")
async def run_compare(request: Request, runtime: RuntimeDep, user: AdminUser, db: Db) -> ReportOut:
    keyset = runtime.keys
    if keyset is None:
        raise restore.RecoveryError("the master key is not loaded", code="master_key_missing")
    accesses = await locations.destinations(db, keyset)
    report = await compare.run_comparison(db, keyset, accesses)
    await audit.record(
        db,
        action="recovery.compare",
        actor=user.id,
        actor_name=user.username,
        ip=client_ip(request),
        detail={"differences": len(report["differences"])},
    )
    await db.commit()
    return ReportOut(report=report)


class HoldOut(BaseModel):
    held: bool
    since: str | None = None
    """When the installation was restored from the catalog (ISO 8601)."""
    catalog_created_at: str | None = None
    """Date of the catalog copy it was restored from."""


def _hold_out(value: dict[str, Any] | None) -> HoldOut:
    if value is None:
        return HoldOut(held=False)
    return HoldOut(
        held=True, since=value.get("since"), catalog_created_at=value.get("catalog_created_at")
    )


@admin.get("/hold")
async def hold_state(db: Db) -> HoldOut:
    """The recovery hold (stage 11, Resolved 22): shown to administrators on every page."""
    value = await hold.state(db)
    await db.commit()
    return _hold_out(value)


@admin.post("/hold/confirm", dependencies=[Depends(require_step_up)])
async def confirm_old_central_off(
    request: Request, runtime: RuntimeDep, user: AdminUser, step_up: StepUpCode, db: Db
) -> HoldOut:
    """An administrator confirms that the old central is off: rounds, backups, forget/prune
    and catalog copies run again. Already released: answered as it is, the code is not
    spent."""
    # The hold is removed first and the code spent after, in one transaction: when another
    # administrator confirmed meanwhile nothing is removed, and the rollback leaves this
    # request's code unspent; a refused code rolls the removal back.
    released = await hold.release(db)
    if released is None:
        await db.rollback()
        return HoldOut(held=False)
    await step_up.spend(db)
    await audit.record(
        db,
        action="recovery.hold_release",
        actor=user.id,
        actor_name=user.username,
        ip=client_ip(request),
        detail={
            "since": released.get("since"),
            "catalog_created_at": released.get("catalog_created_at"),
        },
    )
    await db.commit()
    log.warning("recovery hold released: the old central is confirmed off")
    # The catalog copies resume at once; the scheduler and the maintenance pick the change
    # up at their next tick (runs due meanwhile stay skipped: no grace).
    if runtime.catalog is not None:
        runtime.catalog.notify_round_finished()
    return HoldOut(held=False)


router.include_router(admin)
