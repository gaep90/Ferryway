"""FastAPI dependencies for authenticated routes.

- :func:`require_ready`: 503 while the setup wizard has not finished.
- :func:`current_context` / :func:`current_user`: valid session cookie or 401; refreshes the
  idle timer, except for requests marked ``X-Ferryway-Background: 1`` (automatic refreshes of
  the web interface, such as the nodes page polling): they need a valid session but do not
  count as activity, so an open page alone never keeps a session alive (specification,
  "Sicurezza": a session ends after 30 minutes of inactivity).
- An API token (``Authorization: Bearer``) passes :func:`current_user` only, for reads, as an
  observer; routes on :func:`current_context` (account, sign-out) refuse it.
- :func:`require_admin`: 403 for observers (audited as ``auth.forbidden``, outcome denied).
- :func:`require_step_up`: a fresh TOTP code in ``X-Ferryway-Totp`` (replay protected; wrong
  codes count towards the lockout). Without it, or with a refused code: 403 with header
  ``X-Ferryway-Step-Up: required`` (audited as ``auth.step_up``). An accepted code is not
  spent here and no transaction stays open, so the route can do slow work (password hashing)
  first: the route calls :meth:`StepUp.spend` in the transaction that commits its change. A
  request refused before that (invalid body, taken username, last admin...) can be repeated
  with the same code. Declare it after :func:`require_admin` so an observer never spends a
  code, and take its :class:`StepUp` as a parameter (``StepUpCode``) to spend it.
"""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, clock
from ferryway_central.auth import api_tokens, lockout, mfa, sessions
from ferryway_central.db.models import Outcome, Role, TotpCredential, User, UserSession
from ferryway_central.deps import READ_METHODS, get_db, get_keys, get_runtime, write_session
from ferryway_central.runtime import Runtime
from ferryway_central.security.keys import KeySet

STEP_UP_HEADER = "X-Ferryway-Totp"
STEP_UP_REQUIRED_HEADER = "X-Ferryway-Step-Up"
BACKGROUND_HEADER = "X-Ferryway-Background"

Db = Annotated[AsyncSession, Depends(get_db)]


def client_ip(request: Request) -> str | None:
    """Address of the client. Behind a reverse proxy listed in ``FERRYWAY_TRUSTED_PROXIES``
    this is the address the proxy reports in ``X-Forwarded-For``; otherwise the peer."""
    return request.client.host if request.client else None


def require_ready(runtime: Annotated[Runtime, Depends(get_runtime)]) -> None:
    if not runtime.setup_completed:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "setup not completed; finish the setup wizard"
        )


@dataclass(frozen=True)
class AuthContext:
    user: User
    session: UserSession


async def current_context(
    request: Request, db: Db, _ready: Annotated[None, Depends(require_ready)]
) -> AuthContext:
    token = request.cookies.get(sessions.COOKIE_NAME)
    now = clock.utcnow()
    found = await sessions.find_session(db, token, now=now) if token else None
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not logged in or session expired")
    session, user = found
    if request.headers.get(BACKGROUND_HEADER) != "1":
        await db.commit()  # no transaction stays open for the route
        if sessions.touch_due(session, now=now):
            async with write_session(request, db) as write:
                await sessions.touch(write, session, now=now)
                await write.commit()
    return AuthContext(user, session)


async def current_user(
    request: Request, db: Db, _ready: Annotated[None, Depends(require_ready)]
) -> User:
    """The user of the session, or, with an ``Authorization: Bearer`` header, the creator of the
    API token seen as an observer (read-only requests, never the cookie as a fallback)."""
    token = api_tokens.bearer(request.headers.get("Authorization"))
    if token is None:
        return (await current_context(request, db, None)).user
    now = clock.utcnow()
    found = await api_tokens.find(db, token, now=now)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "API token not valid")
    row, user = found
    if request.method not in READ_METHODS:
        await _deny(db, request, user, "auth.forbidden", "api_token")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "an API token can only read")
    await db.commit()  # no transaction stays open for the route
    if api_tokens.touch_due(row, now=now):
        async with write_session(request, db) as write:
            await api_tokens.touch(write, row.id, now=now)
            await write.commit()
    db.expunge(user)  # the role below is for this request only
    user.role = Role.OBSERVER.value
    return user


async def _deny(db: AsyncSession, request: Request, user: User, action: str, reason: str) -> None:
    async with write_session(request, db) as write:
        await audit.record(
            write,
            action=action,
            outcome=Outcome.DENIED,
            actor=user.id,
            actor_name=user.username,
            ip=client_ip(request),
            detail={"path": request.url.path, "method": request.method, "reason": reason},
        )
        await write.commit()


async def require_admin(
    request: Request, db: Db, user: Annotated[User, Depends(current_user)]
) -> User:
    if user.role != Role.ADMIN.value:
        await _deny(db, request, user, "auth.forbidden", "role")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "this action requires the admin role")
    return user


class StepUpRefusedError(Exception):
    """403 with header ``X-Ferryway-Step-Up: required``; the message is safe to show."""

    status = 403

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code
        self.headers = {STEP_UP_REQUIRED_HEADER: "required"}


_CODE_REFUSED = "wrong or already used code; wait for the next code from your authenticator app"


@dataclass(frozen=True)
class StepUp:
    """A step-up code that matched but is not spent yet (see the module docstring)."""

    totp_id: UUID
    step: int

    async def spend(self, db: AsyncSession) -> None:
        """Spend the code in the current transaction (commit with the change). Raises
        :class:`StepUpRefusedError` if another request spent it meanwhile."""
        cred = await db.get(TotpCredential, self.totp_id)
        if cred is None or not await mfa.spend_step(db, cred, self.step):
            raise StepUpRefusedError(_CODE_REFUSED, code="code_rejected")


async def require_step_up(
    request: Request,
    db: Db,
    user: Annotated[User, Depends(current_user)],
    keys: Annotated[KeySet, Depends(get_keys)],
) -> StepUp:
    code = request.headers.get(STEP_UP_HEADER)
    if not code:
        await _deny(db, request, user, "auth.step_up", "missing")
        raise StepUpRefusedError(
            f"confirm this action with a current authenticator code in the {STEP_UP_HEADER} header",
            code="step_up_required",
        )
    now = clock.utcnow()
    state = await lockout.hold(db, user.id)
    if lockout.is_locked(state, now=now):
        await _deny(db, request, user, "auth.step_up", "locked")
        raise StepUpRefusedError(
            "too many wrong codes: the account is locked for 5 minutes; try again later",
            code="account_locked",
        )
    cred = await mfa.get_totp(db, user.id)
    step = (
        mfa.match_code(cred, keys.db_secrets, code, now=now)
        if cred is not None and cred.confirmed_at is not None
        else None
    )
    if cred is not None and step is not None:
        await db.commit()  # ends the transaction; nothing spent yet
        return StepUp(cred.id, step)
    ip = client_ip(request)
    await lockout.register_failure(db, user, state, now=now, ip=ip)
    await audit.record(
        db,
        action="auth.step_up",
        outcome=Outcome.FAILURE,
        actor=user.id,
        actor_name=user.username,
        ip=ip,
        detail={"path": request.url.path},
    )
    await db.commit()
    raise StepUpRefusedError(_CODE_REFUSED, code="code_rejected")


CurrentUser = Annotated[User, Depends(current_user)]
CurrentContext = Annotated[AuthContext, Depends(current_context)]
AdminUser = Annotated[User, Depends(require_admin)]
StepUpCode = Annotated[StepUp, Depends(require_step_up)]
