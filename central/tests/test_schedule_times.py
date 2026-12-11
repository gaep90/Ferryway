"""Schedule run times. Expected instants are worked out by hand from the tz rules, not with
zoneinfo:

- Europe/Rome: CET (UTC+1), CEST (UTC+2) from the last Sunday of March to the last Sunday of
  October, switching at 01:00 UTC. In 2026: 29 March and 25 October.
- America/New_York: EST (UTC-5), EDT (UTC-4) from the second Sunday of March to the first Sunday
  of November, switching at 02:00 local. In 2026: 8 March (07:00 UTC) and 1 November (06:00 UTC).
"""

import itertools
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ferryway_central.schedule import (
    RunCheck,
    ScheduleTimes,
    Weekday,
    check_runs,
    next_run_after,
    runs_between,
)

ROME = "Europe/Rome"
NEW_YORK = "America/New_York"
EVERY_DAY = range(7)


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def daily(at: str, zone: str) -> ScheduleTimes:
    return ScheduleTimes.parse(at, EVERY_DAY, zone)


def run_on(schedule: ScheduleTimes, day: date) -> datetime:
    """The run that belongs to local date ``day``: the first one after 23:00 the day before."""
    start = datetime.combine(day, time(0), tzinfo=schedule.zone) - timedelta(hours=1)
    return next_run_after(schedule, start)


# --- daylight saving: clocks jump forward (the time does not exist) -------------------------


@pytest.mark.parametrize(
    ("zone", "day", "at", "expected"),
    [
        # Rome, Sunday 29 March 2026: local 02:00-02:59 does not exist, 03:00 CEST = 01:00 UTC.
        (ROME, date(2026, 3, 29), "01:59", utc(2026, 3, 29, 0, 59)),
        (ROME, date(2026, 3, 29), "02:00", utc(2026, 3, 29, 1, 0)),
        (ROME, date(2026, 3, 29), "02:30", utc(2026, 3, 29, 1, 0)),
        (ROME, date(2026, 3, 29), "02:59", utc(2026, 3, 29, 1, 0)),
        (ROME, date(2026, 3, 29), "03:00", utc(2026, 3, 29, 1, 0)),
        (ROME, date(2026, 3, 29), "03:01", utc(2026, 3, 29, 1, 1)),
        # The days around it keep their own offset.
        (ROME, date(2026, 3, 28), "02:30", utc(2026, 3, 28, 1, 30)),
        (ROME, date(2026, 3, 30), "02:30", utc(2026, 3, 30, 0, 30)),
        # New York, Sunday 8 March 2026: local 02:00-02:59 does not exist, 03:00 EDT = 07:00 UTC.
        (NEW_YORK, date(2026, 3, 8), "01:59", utc(2026, 3, 8, 6, 59)),
        (NEW_YORK, date(2026, 3, 8), "02:00", utc(2026, 3, 8, 7, 0)),
        (NEW_YORK, date(2026, 3, 8), "02:30", utc(2026, 3, 8, 7, 0)),
        (NEW_YORK, date(2026, 3, 8), "02:59", utc(2026, 3, 8, 7, 0)),
        (NEW_YORK, date(2026, 3, 8), "03:00", utc(2026, 3, 8, 7, 0)),
        (NEW_YORK, date(2026, 3, 7), "02:30", utc(2026, 3, 7, 7, 30)),
        (NEW_YORK, date(2026, 3, 9), "02:30", utc(2026, 3, 9, 6, 30)),
    ],
)
def test_missing_local_time_runs_at_first_valid_minute(
    zone: str, day: date, at: str, expected: datetime
) -> None:
    assert run_on(daily(at, zone), day) == expected


def test_gap_runs_once_on_the_gap_day() -> None:
    schedule = daily("02:30", ROME)
    assert runs_between(schedule, utc(2026, 3, 28), utc(2026, 3, 31)) == [
        utc(2026, 3, 28, 1, 30),
        utc(2026, 3, 29, 1, 0),
        utc(2026, 3, 30, 0, 30),
    ]


# --- daylight saving: clocks go back (the time happens twice) -------------------------------


@pytest.mark.parametrize(
    ("zone", "day", "at", "expected"),
    [
        # Rome, Sunday 25 October 2026: local 02:00-02:59 happens twice, first in CEST (UTC+2).
        (ROME, date(2026, 10, 25), "01:59", utc(2026, 10, 24, 23, 59)),
        (ROME, date(2026, 10, 25), "02:00", utc(2026, 10, 25, 0, 0)),
        (ROME, date(2026, 10, 25), "02:30", utc(2026, 10, 25, 0, 30)),
        (ROME, date(2026, 10, 25), "02:59", utc(2026, 10, 25, 0, 59)),
        (ROME, date(2026, 10, 25), "03:00", utc(2026, 10, 25, 2, 0)),
        (ROME, date(2026, 10, 26), "02:30", utc(2026, 10, 26, 1, 30)),
        # New York, Sunday 1 November 2026: local 01:00-01:59 happens twice, first in EDT (UTC-4).
        (NEW_YORK, date(2026, 11, 1), "00:59", utc(2026, 11, 1, 4, 59)),
        (NEW_YORK, date(2026, 11, 1), "01:00", utc(2026, 11, 1, 5, 0)),
        (NEW_YORK, date(2026, 11, 1), "01:30", utc(2026, 11, 1, 5, 30)),
        (NEW_YORK, date(2026, 11, 1), "01:59", utc(2026, 11, 1, 5, 59)),
        (NEW_YORK, date(2026, 11, 1), "02:00", utc(2026, 11, 1, 7, 0)),
        (NEW_YORK, date(2026, 11, 2), "01:30", utc(2026, 11, 2, 6, 30)),
    ],
)
def test_repeated_local_time_runs_at_first_occurrence(
    zone: str, day: date, at: str, expected: datetime
) -> None:
    assert run_on(daily(at, zone), day) == expected


@pytest.mark.parametrize(
    ("zone", "at", "start", "end", "expected"),
    [
        (
            ROME,
            "02:30",
            utc(2026, 10, 24),
            utc(2026, 10, 27),
            [utc(2026, 10, 24, 0, 30), utc(2026, 10, 25, 0, 30), utc(2026, 10, 26, 1, 30)],
        ),
        (
            NEW_YORK,
            "01:30",
            utc(2026, 10, 31),
            utc(2026, 11, 3),
            [utc(2026, 10, 31, 5, 30), utc(2026, 11, 1, 5, 30), utc(2026, 11, 2, 6, 30)],
        ),
    ],
)
def test_repeated_local_time_runs_once(
    zone: str, at: str, start: datetime, end: datetime, expected: list[datetime]
) -> None:
    assert runs_between(daily(at, zone), start, end) == expected


@pytest.mark.parametrize(
    ("zone", "at", "second_occurrence", "next_day_run"),
    [
        # 02:15 CET on 25 Oct (second 02:15) = 01:15 UTC; 02:30 on 26 Oct = 01:30 UTC.
        (ROME, "02:30", utc(2026, 10, 25, 1, 15), utc(2026, 10, 26, 1, 30)),
        # Exactly the second 02:30 is not a run either.
        (ROME, "02:30", utc(2026, 10, 25, 1, 30), utc(2026, 10, 26, 1, 30)),
        # 01:30 EST on 1 Nov (second 01:30) = 06:30 UTC; 01:30 on 2 Nov = 06:30 UTC.
        (NEW_YORK, "01:30", utc(2026, 11, 1, 6, 0), utc(2026, 11, 2, 6, 30)),
        (NEW_YORK, "01:30", utc(2026, 11, 1, 6, 30), utc(2026, 11, 2, 6, 30)),
    ],
)
def test_inside_second_occurrence_the_next_run_is_tomorrow(
    zone: str, at: str, second_occurrence: datetime, next_day_run: datetime
) -> None:
    assert next_run_after(daily(at, zone), second_occurrence) == next_day_run


def test_whole_missing_day_runs_after_the_gap_and_never_twice() -> None:
    # Pacific/Apia skipped Friday 30 December 2011: 29 Dec 23:59:59 UTC-10 was followed by
    # 31 Dec 00:00 UTC+14 (= 30 Dec 10:00 UTC).
    ten = daily("10:00", "Pacific/Apia")
    assert runs_between(ten, utc(2011, 12, 29), utc(2012, 1, 1)) == [
        utc(2011, 12, 29, 20, 0),  # 29 Dec 10:00 UTC-10
        utc(2011, 12, 30, 10, 0),  # 30 Dec 10:00 missing: 31 Dec 00:00 UTC+14
        utc(2011, 12, 30, 20, 0),  # 31 Dec 10:00 UTC+14
        utc(2011, 12, 31, 20, 0),  # 1 Jan 10:00 UTC+14
    ]
    midnight = daily("00:00", "Pacific/Apia")
    # 30 Dec 00:00 moves to 31 Dec 00:00, which is also the 31 Dec run: one run, not two.
    assert runs_between(midnight, utc(2011, 12, 29), utc(2012, 1, 1)) == [
        utc(2011, 12, 29, 10, 0),
        utc(2011, 12, 30, 10, 0),
        utc(2011, 12, 31, 10, 0),
    ]


# --- days of the week -----------------------------------------------------------------------

# 4 whole weeks, Monday 5 January to Sunday 1 February 2026, with fixed offsets (no DST change).
WEEKS_START = date(2026, 1, 5)
FIXED_OFFSET = {ROME: timedelta(hours=1), NEW_YORK: timedelta(hours=-5)}
ALL_SUBSETS = [
    frozenset(days) for size in range(1, 8) for days in itertools.combinations(range(7), size)
]


@pytest.mark.parametrize("zone", [ROME, NEW_YORK])
@pytest.mark.parametrize("at", ["00:30", "12:00", "22:00"])
def test_every_weekday_combination(zone: str, at: str) -> None:
    local = time.fromisoformat(at)
    start = datetime.combine(WEEKS_START, time(0), tzinfo=timezone(FIXED_OFFSET[zone]))
    end = start + timedelta(weeks=4)
    for days in ALL_SUBSETS:
        schedule = ScheduleTimes.parse(at, days, zone)
        expected = [
            (datetime.combine(day, local) - FIXED_OFFSET[zone]).replace(tzinfo=UTC)
            for day in (WEEKS_START + timedelta(days=n) for n in range(28))
            if day.weekday() in days
        ]
        got = runs_between(schedule, start, end)
        assert got == expected, (days, at, zone)
        assert len(got) == 4 * len(days)
        chained, instant = [], start
        for _ in expected:
            instant = next_run_after(schedule, instant)
            chained.append(instant)
        assert chained == expected


def test_weekday_is_the_local_date_not_the_utc_date() -> None:
    # Friday 22:00 in New York is Saturday 03:00 UTC.
    friday_evening = ScheduleTimes.parse("22:00", [Weekday.FRIDAY], NEW_YORK)
    assert next_run_after(friday_evening, utc(2026, 1, 5)) == utc(2026, 1, 10, 3, 0)
    # Monday 00:30 in Rome is Sunday 23:30 UTC.
    monday_night = ScheduleTimes.parse("00:30", [Weekday.MONDAY], ROME)
    assert next_run_after(monday_night, utc(2026, 1, 1)) == utc(2026, 1, 4, 23, 30)


def test_gap_day_keeps_its_weekday() -> None:
    sunday = ScheduleTimes.parse("02:30", [Weekday.SUNDAY], ROME)
    assert next_run_after(sunday, utc(2026, 3, 23)) == utc(2026, 3, 29, 1, 0)
    monday = ScheduleTimes.parse("02:30", [Weekday.MONDAY], ROME)
    assert next_run_after(monday, utc(2026, 3, 23, 12)) == utc(2026, 3, 30, 0, 30)


# --- leap years -----------------------------------------------------------------------------


def test_leap_day_runs() -> None:
    noon = daily("12:00", ROME)
    assert runs_between(noon, utc(2028, 2, 27, 12), utc(2028, 3, 1, 12)) == [
        utc(2028, 2, 28, 11, 0),
        utc(2028, 2, 29, 11, 0),
        utc(2028, 3, 1, 11, 0),
    ]
    assert next_run_after(noon, utc(2027, 2, 28, 11, 0)) == utc(2027, 3, 1, 11, 0)
    # 29 February 2028 is a Tuesday; the Tuesday before is 22 February.
    tuesday = ScheduleTimes.parse("12:00", [Weekday.TUESDAY], ROME)
    assert next_run_after(tuesday, utc(2028, 2, 22, 11, 0)) == utc(2028, 2, 29, 11, 0)
    assert next_run_after(tuesday, utc(2028, 2, 29, 11, 0)) == utc(2028, 3, 7, 11, 0)


@pytest.mark.parametrize(
    ("year", "days"), [(2000, 366), (2026, 365), (2027, 365), (2028, 366), (2100, 365)]
)
@pytest.mark.parametrize("zone", [ROME, NEW_YORK])
def test_runs_per_year(year: int, days: int, zone: str) -> None:
    schedule = daily("02:30", zone)  # inside both DST gaps and the Rome overlap
    first = datetime(year, 1, 1, tzinfo=schedule.zone)
    last = datetime(year + 1, 1, 1, tzinfo=schedule.zone)
    assert len(runs_between(schedule, first, last)) == days


def test_feb_29_absent_in_2100() -> None:
    noon = daily("12:00", ROME)
    assert next_run_after(noon, utc(2100, 2, 28, 11, 0)) == utc(2100, 3, 1, 11, 0)


# --- intervals ------------------------------------------------------------------------------


def test_next_run_is_strictly_after() -> None:
    schedule = daily("02:30", ROME)
    assert next_run_after(schedule, utc(2026, 6, 1, 0, 30)) == utc(2026, 6, 2, 0, 30)
    assert next_run_after(schedule, utc(2026, 6, 1, 0, 29)) == utc(2026, 6, 1, 0, 30)


@pytest.mark.parametrize("zone", [ROME, NEW_YORK])
@pytest.mark.parametrize(
    "middle",
    [
        utc(2026, 3, 29, 1, 0),  # Rome gap run
        utc(2026, 10, 25, 0, 30),  # Rome first 02:30
        utc(2026, 11, 1, 6, 30),  # New York second 01:30
        utc(2026, 3, 8, 7, 0),  # New York gap run
        utc(2026, 7, 1, 12, 34),
    ],
)
def test_adjacent_intervals_split_cleanly(zone: str, middle: datetime) -> None:
    schedule = ScheduleTimes.parse("02:30", [0, 2, 4, 6], zone)
    start, end = utc(2026, 1, 1), utc(2027, 1, 1)
    whole = runs_between(schedule, start, end)
    assert runs_between(schedule, start, middle) + runs_between(schedule, middle, end) == whole
    assert whole == sorted(set(whole))


def test_runs_between_matches_chained_next_run_over_a_year() -> None:
    for zone in (ROME, NEW_YORK):
        for at in ("00:00", "01:30", "02:00", "02:30", "03:00", "23:59"):
            schedule = ScheduleTimes.parse(at, [1, 3, 6], zone)
            start, end = utc(2026, 1, 1), utc(2027, 1, 1)
            chained: list[datetime] = []
            instant = start
            while (instant := next_run_after(schedule, instant)) <= end:
                chained.append(instant)
            assert runs_between(schedule, start, end) == chained, (zone, at)


def test_empty_and_reversed_intervals() -> None:
    schedule = daily("02:30", ROME)
    assert runs_between(schedule, utc(2026, 6, 1), utc(2026, 6, 1)) == []
    assert runs_between(schedule, utc(2026, 6, 2), utc(2026, 6, 1)) == []


def test_any_aware_input_zone_and_utc_output() -> None:
    schedule = daily("02:30", ROME)
    in_new_york = datetime(2026, 5, 31, 20, 0, tzinfo=ZoneInfo(NEW_YORK))  # = 00:00 UTC
    run = next_run_after(schedule, in_new_york)
    assert run == utc(2026, 6, 1, 0, 30)
    assert run.tzinfo is UTC


# --- missed runs (central off): skipped, never recovered, no grace --------------------------

UP_SINCE = utc(2026, 1, 1)  # the central has been running since well before the runs below


def test_run_slightly_late_is_due() -> None:
    schedule = daily("02:30", ROME)
    now = utc(2026, 6, 1, 0, 31)
    assert check_runs(schedule, utc(2026, 6, 1, 0, 29), now, UP_SINCE) == RunCheck(
        missed=(), due=(utc(2026, 6, 1, 0, 30),)
    )


def test_a_tick_a_little_late_while_the_central_runs_still_starts_the_run() -> None:
    # The central was on at run time; the tick came a minute late: not a miss.
    schedule = daily("02:30", ROME)
    check = check_runs(schedule, utc(2026, 6, 1), utc(2026, 6, 1, 0, 31), UP_SINCE)
    assert check == RunCheck(missed=(), due=(utc(2026, 6, 1, 0, 30),))


def test_runs_during_a_stall_are_missed_when_the_caller_passes_the_resume_instant() -> None:
    schedule = daily("02:30", ROME)
    resumed = utc(2026, 6, 1, 2, 0)
    check = check_runs(schedule, utc(2026, 6, 1), utc(2026, 6, 1, 2, 1), resumed)
    assert check == RunCheck(missed=(utc(2026, 6, 1, 0, 30),), due=())


def test_runs_while_the_central_was_off_are_missed() -> None:
    schedule = daily("02:30", ROME)
    # Off from Saturday 28 March to Monday 30 March 2026 03:00 local (01:00 UTC), across the gap.
    restart = utc(2026, 3, 30, 1, 0)
    check = check_runs(schedule, utc(2026, 3, 27, 12), restart, restart)
    assert check == RunCheck(
        missed=(utc(2026, 3, 28, 1, 30), utc(2026, 3, 29, 1, 0), utc(2026, 3, 30, 0, 30)),
        due=(),
    )


def test_missed_and_due_together() -> None:
    schedule = daily("02:30", ROME)
    restart = utc(2026, 6, 3, 0, 20)
    check = check_runs(schedule, utc(2026, 6, 1), utc(2026, 6, 3, 0, 32), restart)
    assert check.missed == (utc(2026, 6, 1, 0, 30), utc(2026, 6, 2, 0, 30))
    assert check.due == (utc(2026, 6, 3, 0, 30),)


def test_running_since_boundary() -> None:
    schedule = daily("02:30", ROME)
    run = utc(2026, 6, 1, 0, 30)
    before = run - timedelta(minutes=1)
    # A run exactly at the start instant is due; one second before it is missed.
    assert check_runs(schedule, before, run, run).due == (run,)
    assert check_runs(schedule, before, run, run + timedelta(seconds=1)).missed == (run,)


def test_no_grace_after_a_restart() -> None:
    # Owner decision: the central was off at 02:30 and back at 02:31; the run is skipped.
    schedule = daily("02:30", ROME)
    run = utc(2026, 6, 1, 0, 30)
    restart = run + timedelta(minutes=1)
    at_startup = check_runs(schedule, utc(2026, 5, 31, 23), restart, restart)
    assert at_startup == RunCheck(missed=(run,), due=())
    # Later ticks of the same process never bring it back.
    later = check_runs(schedule, restart, restart + timedelta(minutes=5), restart)
    assert later == RunCheck(missed=(), due=())


def test_consecutive_checks_see_each_run_once() -> None:
    schedule = ScheduleTimes.parse("02:30", [5, 6], ROME)
    ticks = [utc(2026, 3, 27) + timedelta(minutes=4 * n) for n in range(1000)]
    seen: list[datetime] = []
    for before, after in itertools.pairwise(ticks):
        check = check_runs(schedule, before, after, ticks[0])
        assert check.missed == ()
        seen.extend(check.due)
    assert seen == runs_between(schedule, ticks[0], ticks[-1])
    assert seen == [utc(2026, 3, 28, 1, 30), utc(2026, 3, 29, 1, 0)]


def test_nothing_without_a_last_check_or_when_the_clock_went_back() -> None:
    schedule = daily("02:30", ROME)
    empty = RunCheck(missed=(), due=())
    assert check_runs(schedule, None, utc(2026, 6, 3), UP_SINCE) == empty
    assert check_runs(schedule, utc(2026, 6, 3), utc(2026, 6, 1), UP_SINCE) == empty
    assert check_runs(schedule, utc(2026, 6, 3), utc(2026, 6, 3), UP_SINCE) == empty


# --- time zone of a round -------------------------------------------------------------------


def test_round_without_a_zone_uses_the_installation_zone() -> None:
    schedule = ScheduleTimes.parse("02:30", EVERY_DAY, None, installation_time_zone=NEW_YORK)
    assert schedule.time_zone == NEW_YORK
    assert run_on(schedule, date(2026, 6, 1)) == utc(2026, 6, 1, 6, 30)
    assert ScheduleTimes.parse("02:30", EVERY_DAY, installation_time_zone=ROME).time_zone == ROME


def test_round_zone_wins_over_the_installation_zone() -> None:
    schedule = ScheduleTimes.parse("02:30", EVERY_DAY, ROME, installation_time_zone=NEW_YORK)
    assert schedule.time_zone == ROME
    assert run_on(schedule, date(2026, 6, 1)) == utc(2026, 6, 1, 0, 30)


def test_round_needs_a_zone() -> None:
    with pytest.raises(ValueError, match="installation time zone"):
        ScheduleTimes.parse("02:30", EVERY_DAY)
    with pytest.raises(ValueError, match="installation time zone"):
        ScheduleTimes.parse("02:30", EVERY_DAY, None, installation_time_zone=None)


@pytest.mark.parametrize("own_zone", [None, ROME])
@pytest.mark.parametrize("installation", ["Europe/Nowhere", "", "localtime"])
def test_bad_installation_zone_is_rejected(own_zone: str | None, installation: str) -> None:
    with pytest.raises(ValueError, match="unknown installation time zone"):
        ScheduleTimes.parse("02:30", EVERY_DAY, own_zone, installation_time_zone=installation)


def test_empty_round_zone_is_not_a_missing_one() -> None:
    with pytest.raises(ValueError, match="unknown time zone"):
        ScheduleTimes.parse("02:30", EVERY_DAY, "", installation_time_zone=ROME)


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize("at", ["24:00", "2:30", "02:30:00", "02:60", "", "0230", " 02:30"])
def test_bad_time_is_rejected(at: str) -> None:
    with pytest.raises(ValueError, match="HH:MM"):
        ScheduleTimes.parse(at, EVERY_DAY, ROME)


@pytest.mark.parametrize(
    ("at", "message"),
    [
        (time(2, 30, 15), "whole minutes"),
        (time(2, 30, 0, 1), "whole minutes"),
        (time(2, 30, tzinfo=UTC), "without zone"),
    ],
)
def test_bad_time_object_is_rejected(at: time, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ScheduleTimes(at, frozenset(Weekday), ROME)


@pytest.mark.parametrize(
    "zone",
    ["Europe/Nowhere", "", "../etc/passwd", "localtime", "posixrules", "right/UTC", "CET+1"],
)
def test_unknown_zone_is_rejected(zone: str) -> None:
    with pytest.raises(ValueError, match="unknown time zone"):
        ScheduleTimes.parse("02:30", EVERY_DAY, zone)


def test_days_are_checked() -> None:
    with pytest.raises(ValueError, match="at least one day"):
        ScheduleTimes.parse("02:30", [], ROME)
    with pytest.raises(ValueError):
        ScheduleTimes.parse("02:30", [7], ROME)
    schedule = ScheduleTimes.parse("02:30", [0, 0, 6], ROME)
    assert schedule.weekdays == {Weekday.MONDAY, Weekday.SUNDAY}


def test_naive_datetimes_are_rejected() -> None:
    schedule = daily("02:30", ROME)
    naive = datetime(2026, 6, 1, 12)
    with pytest.raises(ValueError, match="aware"):
        next_run_after(schedule, naive)
    with pytest.raises(ValueError, match="aware"):
        runs_between(schedule, naive, utc(2026, 6, 2))
    with pytest.raises(ValueError, match="aware"):
        runs_between(schedule, utc(2026, 6, 1), naive)
    with pytest.raises(ValueError, match="aware"):
        check_runs(schedule, naive, utc(2026, 6, 2), UP_SINCE)
    with pytest.raises(ValueError, match="aware"):
        check_runs(schedule, utc(2026, 6, 1), naive, UP_SINCE)
    with pytest.raises(ValueError, match="running_since must be an aware"):
        check_runs(schedule, utc(2026, 6, 1), utc(2026, 6, 2), naive)


# --- review: inputs that share one local time zone, fold ------------------------------------


def test_interval_in_the_repeated_hour_with_same_zone_inputs() -> None:
    # 25 Oct 2026, Rome: start 02:50 CEST = 00:50 UTC, end 02:10 CET = 01:10 UTC. Python compares
    # datetimes that share a tzinfo by wall clock (02:10 < 02:50), but the interval is not empty.
    rome = ZoneInfo(ROME)
    schedule = daily("02:55", ROME)
    start = datetime(2026, 10, 25, 2, 50, tzinfo=rome)
    end = datetime(2026, 10, 25, 2, 10, fold=1, tzinfo=rome)
    assert runs_between(schedule, start, end) == [utc(2026, 10, 25, 0, 55)]
    # Restarted at ``end``: the run at 00:55 UTC came while the central was off.
    assert check_runs(schedule, start, end, end) == RunCheck(
        missed=(utc(2026, 10, 25, 0, 55),), due=()
    )
    # Running since ``start`` (same-zone wall clock 02:50 > 02:10): the run is due, not missed.
    assert check_runs(schedule, start, end, start) == RunCheck(
        missed=(), due=(utc(2026, 10, 25, 0, 55),)
    )


def test_time_with_fold_still_runs_at_the_first_occurrence() -> None:
    schedule = ScheduleTimes(time(2, 30, fold=1), frozenset(Weekday), ROME)
    assert run_on(schedule, date(2026, 10, 25)) == utc(2026, 10, 25, 0, 30)
    assert schedule.at.fold == 0


def test_non_ascii_digits_are_rejected() -> None:
    with pytest.raises(ValueError, match="HH:MM"):
        ScheduleTimes.parse("0٢:30", EVERY_DAY, ROME)


def test_bool_is_not_a_weekday() -> None:
    with pytest.raises(ValueError, match="day"):
        ScheduleTimes.parse("02:30", [True], ROME)
