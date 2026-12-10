"""Time helpers. All timestamps in Ferryway are timezone-aware UTC.

Every module reads the time through :func:`utcnow`, which asks the current *source*. Tests
replace the source once with :func:`set_source` and so control every timestamp, also in
modules that imported :func:`utcnow` by name.
"""

from collections.abc import Callable
from datetime import UTC, datetime


def _system_time() -> datetime:
    return datetime.now(UTC)


_source: Callable[[], datetime] = _system_time


def utcnow() -> datetime:
    """Current time as an aware UTC datetime."""
    return _source()


def set_source(source: Callable[[], datetime] | None) -> Callable[[], datetime]:
    """Use ``source`` for :func:`utcnow` (None restores the system clock); returns the previous
    source."""
    global _source
    previous, _source = _source, source or _system_time
    return previous
