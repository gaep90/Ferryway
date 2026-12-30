"""OIDC sign-in, authorization code flow with PKCE (docs/dev/phase3-sign-in-design.md).

The external account replaces the password only: what follows is the same second step. The state
of an attempt travels in an encrypted cookie. The ID token is read straight from the token
endpoint over verified TLS, which OpenID Connect Core 1.0, 3.1.3.7 point 6, accepts in place of
its signature; every other check of that section that applies is made. Messages are fixed: never
an answer of the provider, a code or a token.
"""

import base64
import hashlib
import json
import re
import secrets
import ssl
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID

import httpx2 as httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import ExternalIdentity, OidcProvider
from ferryway_central.security import crypto

TIMEOUT = 10.0
MAX_BODY = 1024 * 1024
ATTEMPT_TTL = timedelta(minutes=10)
LEEWAY = timedelta(seconds=60)
CALLBACK_PATH = "/login/oidc"
_AAD = "oidc:attempt"


class OidcError(Exception):
    """A refused or failed sign-in. ``code`` is stable; the message is safe to show and log."""

    def __init__(self, message: str, *, code: str, status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _bad_answer() -> OidcError:
    return OidcError("the provider gave an answer that is not valid", code="oidc_bad_answer")


@dataclass(frozen=True)
class Attempt:
    """One trip to the provider, kept in the browser's encrypted cookie."""

    purpose: Literal["login", "link"]
    state: str
    nonce: str
    verifier: str
    redirect_uri: str
    issuer: str
    expires: float
    user_id: str | None = None

    def seal(self, key: bytes) -> str:
        blob = crypto.encrypt(key, json.dumps(asdict(self)).encode(), _AAD)
        return base64.urlsafe_b64encode(blob).decode("ascii")

    @staticmethod
    def open(key: bytes, value: str | None, *, state: str, now: datetime) -> "Attempt":
        """The attempt ``value`` holds, if it is the one of ``state`` and still valid."""
        try:
            blob = base64.urlsafe_b64decode((value or "").encode("ascii"))
            found = Attempt(**json.loads(crypto.decrypt(key, blob, _AAD)))
        except (ValueError, TypeError, crypto.DecryptionError):
            found = None
        if (
            found is None
            or not secrets.compare_digest(found.state.encode(), state.encode())
            or now.timestamp() >= found.expires
        ):
            raise OidcError(
                "the sign-in attempt expired or belongs to another browser; start again",
                code="oidc_expired",
                status=410,
            )
        return found


def provider_key(issuer: str) -> str:
    """``ExternalIdentity.provider`` of an issuer."""
    return hashlib.sha256(issuer.encode("utf-8")).hexdigest()


def check_https(url: object) -> str:
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        ok = parts is not None and parts.scheme == "https" and bool(parts.hostname)
        ok = ok and parts is not None and "@" not in parts.netloc and not parts.fragment
    except ValueError:
        ok = False
    if not ok:
        raise OidcError(
            "the address must start with https://", code="oidc_issuer_invalid", status=422
        )
    return str(url)


@dataclass(frozen=True)
class Endpoints:
    issuer: str
    authorization: str
    token: str
    basic_auth: bool
    userinfo: str | None


@dataclass(frozen=True, repr=False)
class Identity:
    """Who signed in at the provider."""

    subject: str
    claims: dict[str, Any]
    access_token: str | None


def username_from(claims: dict[str, Any]) -> str | None:
    """The username of a new user, with only the characters Ferryway allows. A label, never a
    proof of who they are (OpenID Connect Core 1.0, 5.7)."""
    for claim in ("preferred_username", "email", "name"):
        value = claims.get(claim)
        if not isinstance(value, str):
            continue
        plain = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
        found = re.sub(r"[^A-Za-z0-9._@-]+", "-", plain).lstrip("._@-")[:64].rstrip("-")
        if found:
            return found
    return None


class Client:
    """Calls to one provider. ``ca_pem``: the only trusted authority, instead of the system's."""

    def __init__(self, issuer: str, *, ca_pem: str | None) -> None:
        self.issuer = check_https(issuer.strip())
        try:
            verify = (
                ssl.create_default_context(cadata=ca_pem)
                if ca_pem
                else ssl.create_default_context()
            )
        except (ssl.SSLError, ValueError):
            raise OidcError(
                "the certificate authority is not a PEM certificate",
                code="oidc_ca_invalid",
                status=422,
            ) from None
        self._http = httpx.AsyncClient(
            verify=verify, timeout=TIMEOUT, follow_redirects=False, trust_env=False
        )

    async def __aenter__(self) -> "Client":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self._http.aclose()

    async def _json(
        self, method: str, url: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        try:
            async with self._http.stream(
                method, url, headers={"Accept": "application/json", **(headers or {})}, **kwargs
            ) as answer:
                body = b""
                async for chunk in answer.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY:
                        raise _bad_answer()
        except httpx.HTTPError:
            raise OidcError(
                "the provider could not be reached over a trusted connection",
                code="oidc_unreachable",
            ) from None
        try:
            found = json.loads(body)
        except ValueError:
            found = None
        return answer.status_code, found if isinstance(found, dict) else {}

    async def discover(self) -> Endpoints:
        """The provider's published configuration (OpenID Connect Discovery 1.0, 4)."""
        url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        status, found = await self._json("GET", url)
        issuer = found.get("issuer")
        if status != 200 or not isinstance(issuer, str):
            raise _bad_answer()
        if issuer.rstrip("/") != self.issuer.rstrip("/"):
            raise OidcError(
                "the provider calls itself by another address",
                code="oidc_issuer_mismatch",
                status=422,
            )
        methods = found.get("token_endpoint_auth_methods_supported")
        return Endpoints(
            issuer=issuer,
            authorization=check_https(found.get("authorization_endpoint")),
            token=check_https(found.get("token_endpoint")),
            # Absent means client_secret_basic (Discovery 1.0, 3).
            basic_auth=not isinstance(methods, list) or "client_secret_basic" in methods,
            userinfo=check_https(found["userinfo_endpoint"])
            if found.get("userinfo_endpoint")
            else None,
        )

    async def username(self, endpoints: Endpoints, identity: Identity) -> str:
        """Name for a new user: from the ID token, else from UserInfo, whose ``sub`` must be the
        same (OpenID Connect Core 1.0, 5.3.2 and 5.4)."""
        name = username_from(identity.claims)
        if name is None and endpoints.userinfo and identity.access_token:
            bearer = {"Authorization": f"Bearer {identity.access_token}"}
            status, found = await self._json("GET", endpoints.userinfo, headers=bearer)
            if status == 200 and found.get("sub") == identity.subject:
                name = username_from(found)
        if name is None:
            raise OidcError(
                "the provider gave no name for the new user", code="oidc_no_username", status=422
            )
        return name

    async def identify(
        self,
        endpoints: Endpoints,
        attempt: Attempt,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        now: datetime,
    ) -> Identity:
        """Exchange ``code`` and check the ID token."""
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": attempt.redirect_uri,
            "code_verifier": attempt.verifier,
        }
        kwargs: dict[str, Any] = {}
        if endpoints.basic_auth:  # RFC 6749, 2.3.1: both parts form-encoded first
            kwargs["auth"] = (quote(client_id, safe=""), quote(client_secret, safe=""))
        else:
            form |= {"client_id": client_id, "client_secret": client_secret}
        status, found = await self._json("POST", endpoints.token, data=form, **kwargs)
        if status in (400, 401):
            raise OidcError("the provider refused the sign-in", code="oidc_refused", status=401)
        if status != 200:
            raise _bad_answer()
        claims, access = _claims(found.get("id_token")), found.get("access_token")
        subject = check_claims(
            claims, issuer=endpoints.issuer, client_id=client_id, nonce=attempt.nonce, now=now
        )
        return Identity(subject, claims, access if isinstance(access, str) else None)


def _claims(token: object) -> dict[str, Any]:
    try:
        _head, payload, _signature = str(token).split(".")
        found = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        raise _bad_answer() from None
    if not isinstance(found, dict):
        raise _bad_answer()
    return found


def check_claims(
    claims: dict[str, Any], *, issuer: str, client_id: str, nonce: str, now: datetime
) -> str:
    """OpenID Connect Core 1.0, 3.1.3.7, points 2-5 and 9-11; returns ``sub``."""
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    expires, issued, subject = claims.get("exp"), claims.get("iat"), claims.get("sub")
    ok = (
        claims.get("iss") == issuer
        and client_id in audiences
        and (len(audiences) == 1 or "azp" in claims)
        and claims.get("azp", client_id) == client_id
        and isinstance(expires, int | float)
        and now.timestamp() < expires + LEEWAY.total_seconds()
        and isinstance(issued, int | float)
        and issued <= now.timestamp() + LEEWAY.total_seconds()
        and claims.get("nonce") == nonce
        and isinstance(subject, str)
        and 0 < len(subject) <= 255
    )
    if not ok:
        raise OidcError(
            "the provider's answer is not for this sign-in", code="oidc_refused", status=401
        )
    return str(subject)


def begin(
    endpoints: Endpoints,
    *,
    client_id: str,
    origin: str,
    purpose: Literal["login", "link"],
    user_id: UUID | None,
    now: datetime,
) -> tuple[Attempt, str]:
    """A new attempt and the address to send the browser to."""
    attempt = Attempt(
        purpose=purpose,
        state=secrets.token_urlsafe(32),
        nonce=secrets.token_urlsafe(32),
        verifier=secrets.token_urlsafe(48),
        redirect_uri=origin + CALLBACK_PATH,
        issuer=endpoints.issuer,
        expires=(now + ATTEMPT_TTL).timestamp(),
        user_id=str(user_id) if user_id else None,
    )
    digest = hashlib.sha256(attempt.verifier.encode("ascii")).digest()
    query = urlencode(
        {
            "response_type": "code",
            "scope": "openid profile email",
            "client_id": client_id,
            "redirect_uri": attempt.redirect_uri,
            "state": attempt.state,
            "nonce": attempt.nonce,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"),
            "code_challenge_method": "S256",
        }
    )
    joiner = "&" if urlsplit(endpoints.authorization).query else "?"
    return attempt, endpoints.authorization + joiner + query


async def provider(db: AsyncSession) -> OidcProvider | None:
    found: OidcProvider | None = await db.scalar(
        select(OidcProvider).order_by(OidcProvider.created_at).limit(1)
    )
    return found


async def enabled_provider(db: AsyncSession) -> OidcProvider:
    found = await provider(db)
    if found is None or not found.enabled:
        raise OidcError("the OIDC sign-in is off", code="oidc_off", status=409)
    return found


async def linked_users(db: AsyncSession) -> set[UUID]:
    """Users with an external account of the current provider."""
    row = await provider(db)
    if row is None:
        return set()
    return set(
        await db.scalars(
            select(ExternalIdentity.user_id).where(
                ExternalIdentity.provider == provider_key(row.issuer)
            )
        )
    )
