"""Identifiers: UUID version 7 (RFC 9562), time ordered.

Layout: 48-bit Unix time in milliseconds, version, a 42-bit counter (12 bits in ``rand_a``
and the top 30 bits of ``rand_b``, method 1 of RFC 9562 section 6.2), variant and 32 random
bits. The counter starts at a random value with its top bit clear at every new millisecond and
is incremented otherwise, so values are strictly increasing within a process even when the
clock stands still or moves backwards.
"""

import secrets
import threading
import time
import uuid
from datetime import UTC, datetime

_COUNTER_BITS = 42
_COUNTER_MAX = (1 << _COUNTER_BITS) - 1

_lock = threading.Lock()
_last_ms = 0
_counter = 0


def _new_counter() -> int:
    return secrets.randbits(_COUNTER_BITS - 1)


def uuid7() -> uuid.UUID:
    """Return a new UUIDv7, strictly greater than any previous one from this process."""
    global _last_ms, _counter
    with _lock:
        now_ms = time.time_ns() // 1_000_000
        if now_ms > _last_ms:
            _last_ms = now_ms
            _counter = _new_counter()
        else:
            _counter += 1
            if _counter > _COUNTER_MAX:
                _last_ms += 1
                _counter = _new_counter()
        ms, counter = _last_ms, _counter
    tail = secrets.randbits(32)
    value = (
        (ms & 0xFFFF_FFFF_FFFF) << 80
        | 0x7 << 76
        | (counter >> 30) << 64
        | 0b10 << 62
        | (counter & 0x3FFF_FFFF) << 32
        | tail
    )
    return uuid.UUID(int=value)


def uuid7_time(value: uuid.UUID) -> datetime:
    """Creation time embedded in a UUIDv7 (millisecond precision, UTC)."""
    if value.version != 7:
        raise ValueError("not a version 7 UUID")
    return datetime.fromtimestamp((value.int >> 80) / 1000, tz=UTC)
