"""Run times of a schedule (a backup round), computed with :mod:`zoneinfo` only.

A schedule runs at a local wall-clock time ``HH:MM`` on some days of the week, in an IANA time
zone. Each round has its own time zone; when the user picks none, the round uses the time zone
chosen at installation (the specification: times are local to that zone). The zone is resolved
once, when the round is built, and stored with it. Every function takes aware datetimes and
returns aware UTC datetimes. Nothing here reads the clock: the caller passes "now".

Missed runs (owner decision of 10 Dec): a run whose time came while the central was off is
skipped and reported (one alert), never run late. There is no grace period after a restart:
:func:`check_runs` decides by when the central started, not by how late the run is.

Rules at daylight-saving changes (the specification, section on schedules):

- A local time that does not exist (clocks jump forward) runs at the first valid minute after
  the gap. Example: 02:30 in Europe/Rome on the last Sunday of March runs at 03:00 CEST.
- A local time that happens twice (clocks go back) runs once, at its first occurrence
  (``fold=0``). Example: 02:30 in Europe/Rome on the last Sunday of October runs at 02:30 CEST.

The day of the week is the one of the local calendar date the run belongs to, also when a gap
moves the run past midnight. Two runs never share one instant: a repeat is dropped.

Intervals: :func:`next_run_after` is strictly after the instant and :func:`runs_between` is the
half-open interval ``(start, end]``, so consecutive checks ``(a, b]`` and ``(b, c]`` neither drop
nor double-count a run that falls exactly on ``b``.
"""

import enum
import functools
import re
import zoneinfo
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

_MINUTE = timedelta(minutes=1)
_DAY = timedelta(days=1)
# Longest gap in the tz database is one whole day (Pacific/Apia skipped 2011-12-30); keep margin.
_MAX_GAP_MINUTES = 2 * 24 * 60
# Local dates to look back before an instant: a run belongs to its local date but a gap can move
# it into the next one.
_LOOKBACK = timedelta(days=2)
_HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")  # ASCII digits only


class Weekday(enum.IntEnum):
    """Day of the week, numbered like :meth:`datetime.date.weekday` (Monday is 0)."""

    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


# Keys the tz files may carry that do not name a fixed place: "localtime" follows the host
# configuration, "posixrules" is a template, "right/" zones count leap seconds.
_NOT_A_PLACE = ("localtime", "posixrules", "Factory")
_NOT_A_PLACE_PREFIXES = ("posix/", "right/")


def _weekdays(days: Iterable[int]) -> frozenset[Weekday]:
    values = list(days)
    if any(isinstance(day, bool) for day in values):  # bool is an int subclass: True == 1
        raise ValueError("a day of the week is a number from 0 to 6, not a bool")
    return frozenset(Weekday(day) for day in values)


@functools.cache
def known_zones() -> frozenset[str]:
    """The IANA zone names, read once: ``available_timezones`` opens every zone file (about 500)
    at each call. ``__main__.prepare`` makes the first call before the event loop runs."""
    return frozenset(
        key
        for key in zoneinfo.available_timezones()
        if key not in _NOT_A_PLACE and not key.startswith(_NOT_A_PLACE_PREFIXES)
    )


def _require_zone(name: str, value: str) -> str:
    if value not in known_zones():
        raise ValueError(f"unknown {name}: {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class ScheduleTimes:
    """When a schedule runs: local time ``at`` (whole minutes) on ``weekdays`` in ``time_zone``.

    ``time_zone`` is always the resolved IANA name (see :meth:`parse` for the default).
    """

    at: time
    weekdays: frozenset[Weekday]
    time_zone: str

    def __post_init__(self) -> None:
        if self.at.tzinfo is not None:
            raise ValueError("the time of a schedule is a local wall-clock time, without zone")
        if self.at.second or self.at.microsecond:
            raise ValueError("the time of a schedule is in whole minutes")
        # datetime.combine copies fold: fold=1 would pick the second occurrence of a repeated time.
        object.__setattr__(self, "at", self.at.replace(fold=0))
        days = _weekdays(self.weekdays)
        if not days:
            raise ValueError("a schedule runs on at least one day of the week")
        object.__setattr__(self, "weekdays", days)
        _require_zone("time zone", self.time_zone)

    @classmethod
    def parse(
        cls,
        at: str,
        weekdays: Iterable[int],
        time_zone: str | None = None,
        *,
        installation_time_zone: str | None = None,
    ) -> "ScheduleTimes":
        """Build from ``"HH:MM"`` (24-hour), day numbers (Monday is 0) and IANA zone names.

        ``time_zone`` is the round's own zone. When it is None the round takes
        ``installation_time_zone``, the zone chosen at installation; one of the two is required.
        Both are checked when given, so a broken installation setting never goes unnoticed.
        """
        if not _HHMM.fullmatch(at):
            raise ValueError(f"time must be HH:MM (00:00 to 23:59), got {at!r}")
        if installation_time_zone is not None:
            _require_zone("installation time zone", installation_time_zone)
        zone = time_zone if time_zone is not None else installation_time_zone
        if zone is None:
            raise ValueError("a round needs its own time zone or the installation time zone")
        return cls(time.fromisoformat(at), _weekdays(weekdays), zone)

    @property
    def zone(self) -> zoneinfo.ZoneInfo:
        return zoneinfo.ZoneInfo(self.time_zone)


@dataclass(frozen=True, slots=True)
class RunCheck:
    """Runs found by :func:`check_runs`, oldest first."""

    missed: tuple[datetime, ...]
    """Runs whose time came before the central started: record as skipped and alert, never run."""
    due: tuple[datetime, ...]
    """Runs whose time came while the central was running: start now."""


def _require_aware(name: str, value: datetime) -> datetime:
    """``value`` in UTC. Aware datetimes that share one tzinfo compare by wall clock and ignore
    fold, so two instants in the repeated hour of a DST change would compare wrongly."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be an aware datetime")
    return value.astimezone(UTC)


def _resolve(day: date, at: time, zone: zoneinfo.ZoneInfo) -> datetime:
    """UTC instant of the run that belongs to local date ``day``."""
    wall = datetime.combine(day, at)  # fold=0: the first occurrence of a repeated time
    for _ in range(_MAX_GAP_MINUTES + 1):
        instant = wall.replace(tzinfo=zone).astimezone(UTC)
        # A local time exists when it survives the round trip; inside a gap zoneinfo maps it to a
        # different wall time (PEP 495), so walk to the first minute that exists.
        if instant.astimezone(zone).replace(tzinfo=None) == wall:
            return instant
        wall += _MINUTE
    raise RuntimeError(f"no valid local time near {day} {at} in {zone.key}")


def _runs_from(schedule: ScheduleTimes, first_day: date) -> Iterator[datetime]:
    """Runs in increasing order, starting with the local date ``first_day``."""
    zone = schedule.zone
    day = first_day
    last: datetime | None = None
    while True:
        if day.weekday() in schedule.weekdays:
            run = _resolve(day, schedule.at, zone)
            if last is None or run > last:
                last = run
                yield run
        day += _DAY


def _first_day(schedule: ScheduleTimes, instant: datetime) -> date:
    return instant.astimezone(schedule.zone).date() - _LOOKBACK


def next_run_after(schedule: ScheduleTimes, instant: datetime) -> datetime:
    """First run strictly after ``instant``, in UTC."""
    instant = _require_aware("instant", instant)
    for run in _runs_from(schedule, _first_day(schedule, instant)):
        if run > instant:
            return run
    raise AssertionError("unreachable: the run sequence is infinite")  # pragma: no cover


def runs_between(schedule: ScheduleTimes, start: datetime, end: datetime) -> list[datetime]:
    """Runs in ``(start, end]``, oldest first, in UTC. Empty when ``end <= start``."""
    start = _require_aware("start", start)
    end = _require_aware("end", end)
    runs: list[datetime] = []
    if end <= start:
        return runs
    for run in _runs_from(schedule, _first_day(schedule, start)):
        if run > end:
            break
        if run > start:
            runs.append(run)
    return runs


def check_runs(
    schedule: ScheduleTimes, last_check: datetime | None, now: datetime, running_since: datetime
) -> RunCheck:
    """Split the runs in ``(last_check, now]`` into missed and due.

    ``running_since`` is the instant the central (this scheduler) started. A run at or after it is
    due: the central was on at that time, and the scheduler is only a little late, as on every
    tick. A run before it is missed: the central was off at that time. Missed runs are always
    skipped, never recovered, also when the restart comes a minute after the run (owner decision
    of 10 Dec: no grace).

    The periodic tick and the check at startup pass the same ``running_since``. At startup
    ``now`` is close to it, so every run during the stop is missed. After a stall (the host was
    suspended or the process frozen, so the scheduler did not run), the caller passes the instant
    it resumed: runs during the stall are missed like runs while the central was off.

    ``last_check`` is the last instant the scheduler checked this schedule. None, or a value not
    before ``now`` (the clock went back), finds nothing. The caller clamps ``last_check`` to the
    instant the schedule was created or enabled, so runs from before that are not reported.
    """
    now = _require_aware("now", now)
    running_since = _require_aware("running_since", running_since)
    if last_check is None:
        return RunCheck(missed=(), due=())
    last_check = _require_aware("last_check", last_check)
    runs = runs_between(schedule, last_check, now)
    return RunCheck(
        missed=tuple(run for run in runs if run < running_since),
        due=tuple(run for run in runs if run >= running_since),
    )
