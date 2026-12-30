"""Setup wizard API (``/api/v1/setup``). Every call except ``GET /status`` needs the setup code
in the ``X-Setup-Code`` header; see :mod:`ferryway_central.setup.wizard` for the steps.
A refused step is audited (``setup.<step>``, outcome ``failure``, ``reason`` = the error code)."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ferryway_central import agent_endpoint, audit
from ferryway_central.api.schemas import Code, Input, Secret, Username
from ferryway_central.auth.accounts import AccountError
from ferryway_central.auth.deps import Db, client_ip
from ferryway_central.db.models import Language, Outcome
from ferryway_central.deps import get_runtime
from ferryway_central.runtime import Runtime
from ferryway_central.setup import wizard
from ferryway_central.setup.code import SetupCodeGate, WrongSetupCodeError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/setup", tags=["setup"])

SETUP_CODE_HEADER = "X-Setup-Code"

RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


def _setup_open(runtime: Runtime) -> SetupCodeGate:
    gate = runtime.setup_gate
    if runtime.setup_completed or gate is None or not gate.active:
        raise wizard.WizardError("setup already completed", code="setup_completed")
    return gate


async def require_setup_code(request: Request, runtime: RuntimeDep, db: Db) -> AsyncIterator[None]:
    """Valid setup code (rate limited per address); serialises wizard steps.

    Only counted wrong codes are audited: past the per-client and total limits they are
    refused without an audit entry, so clients cannot grow the audit log without bound."""
    gate = _setup_open(runtime)
    ip = client_ip(request)
    try:
        gate.check(ip, request.headers.get(SETUP_CODE_HEADER))
    except WrongSetupCodeError:
        await audit.record(db, action="setup.code", outcome=Outcome.FAILURE, ip=ip)
        await db.commit()
        raise
    async with runtime.setup_lock:
        # A step that waited for the lock while /setup/finish ran must not run after it.
        _setup_open(runtime)
        yield


SetupCode = Depends(require_setup_code)


async def _audited[T](db: Db, request: Request, action: str, step: Callable[[], Awaitable[T]]) -> T:
    """Run a wizard step; a refusal is audited in a transaction of its own."""
    try:
        return await step()
    except (wizard.WizardError, AccountError) as err:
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


class StatusOut(BaseModel):
    mode: Literal["setup", "ready"]
    step: wizard.Step | None
    confirm_groups: list[int] | None = None
    agent_host: str | None = None
    agent_port: int | None = None
    """Proposed values of step ``globals``, from the environment."""


@router.get("/status")
async def get_status(runtime: RuntimeDep, db: Db) -> StatusOut:
    if runtime.setup_completed:
        return StatusOut(mode="ready", step=None)
    step = await wizard.status_step(db, runtime.settings)
    groups = await wizard.confirm_groups(db) if step is wizard.Step.MASTER_KEY_CONFIRM else None
    return StatusOut(
        mode="setup",
        step=step,
        confirm_groups=groups,
        agent_host=runtime.settings.agent_host or None,
        agent_port=runtime.settings.agent_port,
    )


class AdminIn(Input):
    username: Username
    password: Secret


class AdminOut(BaseModel):
    otpauth: str
    secret: str


@router.post("/admin", dependencies=[SetupCode])
async def create_admin(body: AdminIn, request: Request, runtime: RuntimeDep, db: Db) -> AdminOut:
    created = await _audited(
        db,
        request,
        "setup.admin",
        lambda: wizard.create_admin(
            db,
            runtime.settings,
            username=body.username,
            password=body.password,
            ip=client_ip(request),
        ),
    )
    return AdminOut(otpauth=created.otpauth, secret=created.secret)


class CodeIn(Input):
    code: Code


class RecoveryCodesOut(BaseModel):
    recovery_codes: list[str]


@router.post("/admin/totp", dependencies=[SetupCode])
async def confirm_admin_totp(
    body: CodeIn, request: Request, runtime: RuntimeDep, db: Db
) -> RecoveryCodesOut:
    codes = await _audited(
        db,
        request,
        "setup.admin_totp",
        lambda: wizard.confirm_admin_totp(
            db, runtime.settings, code=body.code, ip=client_ip(request)
        ),
    )
    return RecoveryCodesOut(recovery_codes=codes)


class MasterKeyOut(BaseModel):
    master_key: str
    confirm_groups: list[int]


class MasterKeyIn(Input):
    replace: bool = False
    """A new key in place of the one that waits for its check."""


@router.post("/master-key", dependencies=[SetupCode])
async def generate_master_key(
    request: Request, runtime: RuntimeDep, db: Db, body: MasterKeyIn | None = None
) -> MasterKeyOut:
    replace = body is not None and body.replace
    created = await _audited(
        db,
        request,
        "setup.master_key",
        lambda: wizard.generate_master_key(db, runtime, ip=client_ip(request), replace=replace),
    )
    return MasterKeyOut(master_key=created.text, confirm_groups=created.confirm_groups)


class ConfirmIn(Input):
    groups: dict[int, Annotated[str, Field(max_length=32)]]


class StepOut(BaseModel):
    step: wizard.Step


@router.post("/master-key/confirm", dependencies=[SetupCode])
async def confirm_master_key(
    body: ConfirmIn, request: Request, runtime: RuntimeDep, db: Db
) -> StepOut:
    await _audited(
        db,
        request,
        "setup.master_key_confirm",
        lambda: wizard.confirm_master_key(db, runtime, groups=body.groups, ip=client_ip(request)),
    )
    return StepOut(step=await wizard.current_step(db))


class GlobalsIn(Input):
    agent_host: Annotated[str, Field(min_length=1, max_length=253)]
    agent_port: int
    timezone: Annotated[str, Field(min_length=1, max_length=64)]
    language: Language


@router.post("/globals", dependencies=[SetupCode])
async def set_globals(body: GlobalsIn, request: Request, db: Db) -> StepOut:
    await _audited(
        db,
        request,
        "setup.globals",
        lambda: wizard.set_globals(
            db,
            agent_host=body.agent_host,
            agent_port=body.agent_port,
            timezone=body.timezone,
            language=body.language,
            ip=client_ip(request),
        ),
    )
    return StepOut(step=await wizard.current_step(db))


class FinishOut(BaseModel):
    mode: Literal["ready"]
    ca_fingerprint: str


@router.post("/finish", dependencies=[SetupCode])
async def finish(request: Request, runtime: RuntimeDep, db: Db) -> FinishOut:
    fingerprint = await _audited(
        db, request, "setup.finish", lambda: wizard.finish(db, runtime, ip=client_ip(request))
    )
    try:  # the agent port now gets a certificate from the new CA
        await agent_endpoint.refresh(runtime)
    except Exception:
        log.exception("could not write the agent port certificate; it is retried every hour")
    return FinishOut(mode="ready", ca_fingerprint=fingerprint)
