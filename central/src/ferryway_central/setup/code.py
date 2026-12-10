"""Setup code: proof that the person using the wizard can read the central's log.

Generated at startup while setup is not completed (128 random bits, base32 grouped like the
master key) and logged once at WARNING by the caller: the only secret allowed in logs (owner
decision of 10 Dec). Only its SHA-256 is kept, in memory: a restart prints a new code.
Wrong codes are limited to :data:`MAX_FAILURES` per :data:`FAILURE_WINDOW` per client (see
:func:`ferryway_central.auth.ratelimit.client_key`) and :data:`GLOBAL_MAX_FAILURES` in total;
past a limit they are refused without being counted or audited. The correct code is always
accepted: with 128 bits the limit is not needed against guessing, and refusing it would let
anyone sharing the owner's address (same NAT, a proxy not listed as trusted) lock the owner out.
"""

import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta

from ferryway_central.auth.ratelimit import FailureLimiter
from ferryway_central.security.keys import MasterKeyError, decode_grouped, encode_grouped

CODE_BYTES = 16
MAX_FAILURES = 5
GLOBAL_MAX_FAILURES = 100
FAILURE_WINDOW = timedelta(minutes=15)


class SetupCodeError(Exception):
    """Base class; ``status`` is the HTTP status to answer with, ``code`` the machine code."""

    status = 401
    code = "setup_code_wrong"


class WrongSetupCodeError(SetupCodeError):
    """Missing or wrong code."""


class SetupCodeRateLimitedError(SetupCodeError):
    """Too many wrong codes from this address."""

    status = 429
    code = "setup_code_rate_limited"


def _digest(text: str) -> bytes | None:
    try:
        raw = decode_grouped(text, CODE_BYTES)
    except MasterKeyError:
        return None
    return hashlib.sha256(raw).digest()


class SetupCodeGate:
    """Checks setup codes against the hash of the current one, with per-address limits."""

    def __init__(self, code: str, *, now: Callable[[], datetime] | None = None) -> None:
        digest = _digest(code)
        if digest is None:
            raise ValueError("invalid setup code")
        self._digest: bytes | None = digest
        self._limiter = FailureLimiter(
            MAX_FAILURES,
            FAILURE_WINDOW,
            global_max=GLOBAL_MAX_FAILURES,
            name="wrong setup codes",
            now=now,
        )

    @classmethod
    def generate(cls) -> tuple["SetupCodeGate", str]:
        """A gate for a new random code, and the code text (to log once)."""
        code = encode_grouped(secrets.token_bytes(CODE_BYTES))
        return cls(code), code

    @property
    def active(self) -> bool:
        return self._digest is not None

    def invalidate(self) -> None:
        """Refuse every code from now on (setup finished)."""
        self._digest = None

    def check(self, client: str | None, supplied: str | None) -> None:
        """Accept ``supplied`` or raise a :class:`SetupCodeError`. A wrong code is counted
        (:class:`WrongSetupCodeError`, to be audited) unless the limit is reached
        (:class:`SetupCodeRateLimitedError`, not counted)."""
        candidate = _digest(supplied) if supplied else None
        expected = self._digest
        if candidate and expected and hmac.compare_digest(candidate, expected):
            return
        if self._limiter.blocked(client):
            raise SetupCodeRateLimitedError(
                "too many wrong setup codes; wait 15 minutes, then enter the code again"
            )
        self._limiter.add(client)
        raise WrongSetupCodeError(
            "missing or wrong setup code; copy it from the central's log (it changes at restart)"
        )
