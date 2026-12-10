"""Time-based one-time codes (RFC 6238 via pyotp) and recovery codes.

TOTP parameters: SHA-1, 6 digits, 30 s steps, accepted window of one step before and after the
current one. A code is accepted only for a step greater than the last step used by the same
credential (replay protection; the caller stores the returned step atomically).

Recovery codes: :data:`RECOVERY_CODE_COUNT` single-use codes of 80 random bits, base32 in
groups of 4 (``ABCD-EFGH-IJKL-MNOP``); stored as Argon2id hashes of the normalised form.
"""

import hmac
import re
import secrets
from datetime import datetime

import pyotp

from ferryway_central.security.keys import encode_grouped

ISSUER = "Ferryway"
DIGITS = 6
INTERVAL = 30
WINDOW = 1
SECRET_CHARS = 32  # base32 characters: 160 bits

RECOVERY_CODE_COUNT = 10
RECOVERY_CODE_BYTES = 10  # 80 bits -> 16 base32 characters

_CODE_RE = re.compile(r"^[0-9]{6}$")
_RECOVERY_RE = re.compile(r"^[A-Z2-7]{16}$")


def new_secret() -> str:
    """New random TOTP secret (base32, 160 bits)."""
    return pyotp.random_base32(SECRET_CHARS)


def _totp(secret: str) -> pyotp.TOTP:
    return pyotp.TOTP(secret, digits=DIGITS, interval=INTERVAL)


def provisioning_uri(secret: str, account: str) -> str:
    """``otpauth://`` URI for authenticator apps (rendered as a QR code by the web UI)."""
    return _totp(secret).provisioning_uri(account, issuer_name=ISSUER)


def step_at(moment: datetime) -> int:
    """Time step (counter) of ``moment``."""
    return int(moment.timestamp()) // INTERVAL


def code_at(secret: str, moment: datetime) -> str:
    """The code valid at ``moment`` (used by tests and tools)."""
    return _totp(secret).generate_otp(step_at(moment))


def normalize_code(text: str) -> str | None:
    """Six digits without spaces, or None if ``text`` cannot be a TOTP code."""
    compact = "".join(text.split())
    return compact if _CODE_RE.match(compact) else None


def match_step(secret: str, code: str, moment: datetime, last_used_step: int | None) -> int | None:
    """The step ``code`` is valid for, within the window around ``moment`` and strictly after
    ``last_used_step``; None if it is wrong, expired or a replay."""
    normalized = normalize_code(code)
    if normalized is None:
        return None
    totp = _totp(secret)
    current = step_at(moment)
    found: int | None = None
    for step in range(current - WINDOW, current + WINDOW + 1):
        if step < 0 or (last_used_step is not None and step <= last_used_step):
            continue
        if hmac.compare_digest(totp.generate_otp(step), normalized) and found is None:
            found = step
    return found


def new_recovery_codes() -> list[str]:
    """:data:`RECOVERY_CODE_COUNT` new recovery codes in display form."""
    return [
        encode_grouped(secrets.token_bytes(RECOVERY_CODE_BYTES)) for _ in range(RECOVERY_CODE_COUNT)
    ]


def normalize_recovery_code(text: str) -> str | None:
    """Canonical form (upper case, no dashes or spaces) or None if it cannot be one."""
    compact = "".join(text.split()).replace("-", "").upper()
    return compact if _RECOVERY_RE.match(compact) else None
