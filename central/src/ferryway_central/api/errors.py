"""Error responses: ``{"detail": "<message>"}``, never echoing request values. Domain errors
also carry ``"code"``: a stable machine code (``username_invalid``, ``account_locked``...) that
clients map to their own messages.

FastAPI's default validation error body repeats the submitted value (``input``), which could be
a password or a code: :func:`validation_error` drops it.
"""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ferryway_central.auth.accounts import AccountError
from ferryway_central.auth.deps import StepUpRefusedError
from ferryway_central.auth.flow import AuthError
from ferryway_central.auth.oidc import OidcError
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.nodes.errors import NodeError
from ferryway_central.notify.channels import ChannelError
from ferryway_central.operations.dispatcher import OperationRefusedError
from ferryway_central.portainer.client import PortainerError
from ferryway_central.security.passwords import HasherBusyError
from ferryway_central.setup.code import SetupCodeError
from ferryway_central.setup.wizard import WizardError
from ferryway_central.stacks.errors import StackError


async def validation_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors: list[dict[str, Any]] = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type", "")}
        for err in exc.errors()
    ]
    return JSONResponse({"detail": errors}, status_code=422)


async def domain_error(_request: Request, exc: Exception) -> JSONResponse:
    status = getattr(exc, "status", 400)
    body: dict[str, Any] = {"detail": str(exc)}
    code = getattr(exc, "code", None)
    if code:
        body["code"] = code
    return JSONResponse(body, status_code=status, headers=getattr(exc, "headers", None))


DOMAIN_ERRORS: tuple[type[Exception], ...] = (
    AuthError,
    AccountError,
    ChannelError,
    DestinationError,
    HasherBusyError,
    NodeError,
    OidcError,
    OperationRefusedError,
    PortainerError,
    SetupCodeError,
    StackError,
    StepUpRefusedError,
    WizardError,
)


def install(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, validation_error)
    for exc_type in DOMAIN_ERRORS:
        app.add_exception_handler(exc_type, domain_error)
