"""Retention policy: unit tests, time zones and DST, the 8-month simulation (acceptance test P14)
and seeded property tests against an independent brute-force oracle."""

import dataclasses
import random
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable
from datetime import UTC, date, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

import pytest

from ferryway_central.retention import (
    PRE_RESTORE_KEEP,
    CopyKind,
    CopyRecord,
    KeepReason,
    RetentionPlan,
    RetentionPolicy,
    Rule,
    plan_retention,
)

ROME = ZoneInfo("Europe/Rome")
NEW_YORK = ZoneInfo("America/New_York")
AUCKLAND = ZoneInfo("Pacific/Auckland")
ONLY_DAILY = RetentionPolicy(daily=7, weekly=0, monthly=0)
NOTHING = RetentionPolicy(daily=0, weekly=0, monthly=0)
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def at(day: date, hour: int = 0, minute: int = 30, tz: tzinfo = ROME) -> datetime:
    """Local wall time in ``tz`` as an aware UTC datetime (fold=0 on ambiguous times)."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(UTC)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)  # type: ignore[misc]


def plan(
    copies: Iterable[CopyRecord],
    policy: RetentionPolicy = RetentionPolicy(),  # noqa: B008 - frozen, never mutated
    now: datetime = NOW,
    tz: tzinfo = ROME,
) -> RetentionPlan:
    return plan_retention(copies, policy, now=now, tz=tz)


def rules(result: RetentionPlan, copy_id: str) -> set[Rule]:
    return {reason.rule for reason in result.reasons(copy_id)}


def check_invariants(copies: list[CopyRecord], result: RetentionPlan) -> None:
    ids = [copy.id for copy in copies]
    kept = [k.id for k in result.keep]
    assert sorted(kept + list(result.forget)) == sorted(ids), "keep and forget partition input"
    assert not set(kept) & set(result.forget)
    assert all(k.reasons for k in result.keep)
    forget = set(result.forget)
    assert not any(copy.pinned and copy.id in forget for copy in copies)
    counting = sorted((c for c in copies if not c.hot), key=lambda c: (c.created_at, c.id))
    if counting:
        last = ([c for c in counting if c.complete] or counting)[-1]
        assert last.id not in forget, "the last successful copy is never forgotten"


# --- independent oracle --------------------------------------------------------------------


def oracle(
    copies: list[CopyRecord], policy: RetentionPolicy, now: datetime, tz: tzinfo
) -> dict[str, set[Rule]]:
    """Brute force, written apart from the module: tuple period keys, one scan per period."""
    out: dict[str, set[Rule]] = defaultdict(set)
    counting = [c for c in copies if not c.hot]

    def local(c: CopyRecord) -> date:
        return c.created_at.astimezone(tz).date()

    keyfns: list[tuple[Rule, int, Callable[[date], Hashable]]] = [
        (Rule.DAILY, policy.daily, lambda d: (d.year, d.month, d.day)),
        (Rule.WEEKLY, policy.weekly, lambda d: (d.isocalendar().year, d.isocalendar().week)),
        (Rule.MONTHLY, policy.monthly, lambda d: (d.year, d.month)),
    ]
    for rule, count, keyfn in keyfns:
        periods = sorted({keyfn(local(c)) for c in counting}, reverse=True)  # type: ignore[type-var]
        for period in periods[:count]:
            members = [c for c in counting if keyfn(local(c)) == period]
            pool = [c for c in members if c.complete] or members
            best = max(pool, key=lambda c: (c.created_at, c.id))
            out[best.id].add(rule)
    if counting:
        complete = [c for c in counting if c.complete]
        best = max(complete or counting, key=lambda c: (c.created_at, c.id))
        out[best.id].add(Rule.LAST_SUCCESSFUL)
    for c in copies:
        if c.pinned:
            out[c.id].add(Rule.PINNED)
        if c.kind == CopyKind.PRE_RESTORE and (now - c.created_at) < timedelta(days=14):
            out[c.id].add(Rule.PRE_RESTORE)
        if c.kind == CopyKind.MIGRATION and c.migration_pending:
            out[c.id].add(Rule.MIGRATION_PENDING)
    return dict(out)


def as_rule_map(result: RetentionPlan) -> dict[str, set[Rule]]:
    return {k.id: {r.rule for r in k.reasons} for k in result.keep}


# --- basics ----------------------------------------------------------------------------------


def test_defaults_are_7_4_6() -> None:
    assert RetentionPolicy() == RetentionPolicy(daily=7, weekly=4, monthly=6)
    assert timedelta(days=14) == PRE_RESTORE_KEEP


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"daily": -1}, ValueError),
        ({"weekly": 10_001}, ValueError),
        ({"monthly": True}, TypeError),
        ({"daily": 1.5}, TypeError),
    ],
)
def test_policy_is_validated(kwargs: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        RetentionPolicy(**kwargs)  # type: ignore[arg-type]


def test_empty_input() -> None:
    assert plan([]) == RetentionPlan(keep=(), forget=())


@pytest.mark.parametrize(
    "copies",
    [
        [CopyRecord("a", datetime(2026, 1, 1, 12))],  # naive
        [CopyRecord("a", utc(2026, 1, 1)), CopyRecord("a", utc(2026, 1, 2))],  # duplicate id
        [CopyRecord("a", utc(2026, 1, 1), hot=True)],  # hot but not a migration copy
        [CopyRecord("a", utc(2026, 1, 1), kind="image")],  # type: ignore[arg-type]
    ],
)
def test_bad_input_is_rejected(copies: list[CopyRecord]) -> None:
    with pytest.raises(ValueError, match="copy"):
        plan(copies)


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError, match="now"):
        plan([], now=datetime(2026, 1, 1))


def test_daily_counts_days_that_have_a_copy_not_calendar_days() -> None:
    # A stack idle for months still keeps its last 7 copy-days.
    days = [date(2026, 1, d) for d in (2, 3, 5, 8, 13, 21, 22, 30)]
    copies = [CopyRecord(f"c{d.day}", at(d)) for d in days]
    result = plan(copies, ONLY_DAILY, now=utc(2026, 12, 1))
    assert result.forget == ("c2",)
    assert result.reasons("c3") == (KeepReason(Rule.DAILY, "2026-01-03"),)


def test_period_keeps_the_last_complete_copy() -> None:
    day = date(2026, 6, 10)
    copies = [
        CopyRecord("early", at(day, 1)),
        CopyRecord("late-complete", at(day, 9)),
        CopyRecord("later-incomplete", at(day, 20), complete=False),
    ]
    result = plan(copies, ONLY_DAILY)
    assert result.kept_ids == {"late-complete"}
    assert rules(result, "late-complete") == {Rule.DAILY, Rule.LAST_SUCCESSFUL}
    assert result.forget == ("early", "later-incomplete")


def test_incomplete_copy_counts_when_the_period_has_no_complete_one() -> None:
    copies = [
        CopyRecord("mon", at(date(2026, 6, 8))),
        CopyRecord("tue-a", at(date(2026, 6, 9), 1), complete=False),
        CopyRecord("tue-b", at(date(2026, 6, 9), 2), complete=False),
    ]
    result = plan(copies, RetentionPolicy(daily=7, weekly=1, monthly=0))
    assert result.reasons("tue-b") == (KeepReason(Rule.DAILY, "2026-06-09"),)
    # The week has a complete copy: that one, not the newer incomplete one, is the weekly copy.
    assert rules(result, "mon") == {Rule.DAILY, Rule.WEEKLY, Rule.LAST_SUCCESSFUL}
    assert result.forget == ("tue-a",)


def test_last_successful_copy_survives_any_policy() -> None:
    copies = [
        CopyRecord("old", at(date(2024, 1, 1))),
        CopyRecord("older-incomplete", at(date(2023, 12, 1)), complete=False),
        CopyRecord("newest-incomplete", at(date(2024, 2, 1)), complete=False),
    ]
    result = plan(copies, NOTHING)
    assert result.reasons("old") == (KeepReason(Rule.LAST_SUCCESSFUL),)
    assert set(result.forget) == {"older-incomplete", "newest-incomplete"}
    # With no complete copy at all, the newest copy is the best there is.
    only_incomplete = [c for c in copies if not c.complete]
    assert plan(only_incomplete, NOTHING).kept_ids == {"newest-incomplete"}


def test_pinned_copies_are_kept() -> None:
    copies = [
        CopyRecord("pinned", at(date(2020, 5, 5)), pinned=True),
        CopyRecord("plain", at(date(2020, 5, 6))),
        CopyRecord("new", at(date(2026, 5, 6))),
    ]
    result = plan(copies, NOTHING)
    assert result.reasons("pinned") == (KeepReason(Rule.PINNED),)
    assert result.forget == ("plain",)


def test_pre_restore_copies_are_kept_14_days() -> None:
    made = utc(2026, 11, 26, 12)
    copies = [CopyRecord("pre", made, kind=CopyKind.PRE_RESTORE), CopyRecord("new", NOW)]
    just_before = plan(copies, NOTHING, now=made + PRE_RESTORE_KEEP - timedelta(seconds=1))
    assert just_before.reasons("pre") == (KeepReason(Rule.PRE_RESTORE),)
    assert plan(copies, NOTHING, now=made + PRE_RESTORE_KEEP).forget == ("pre",)


def test_pre_restore_copy_counts_as_a_copy_of_its_day() -> None:
    day = date(2026, 6, 10)
    copies = [
        CopyRecord("nightly", at(day, 2)),
        CopyRecord("pre", at(day, 15), kind=CopyKind.PRE_RESTORE),
    ]
    result = plan(copies, ONLY_DAILY, now=at(day, 16))
    assert rules(result, "pre") == {Rule.DAILY, Rule.LAST_SUCCESSFUL, Rule.PRE_RESTORE}
    assert result.forget == ("nightly",)


def test_migration_copies_are_kept_until_confirmation() -> None:
    copies = [
        CopyRecord("mig", at(date(2025, 1, 1)), kind=CopyKind.MIGRATION, migration_pending=True),
        CopyRecord("new", at(date(2026, 1, 1))),
    ]
    assert plan(copies, NOTHING).reasons("mig") == (KeepReason(Rule.MIGRATION_PENDING),)
    confirmed = [dataclasses.replace(c, migration_pending=False) for c in copies]
    assert plan(confirmed, NOTHING).forget == ("mig",)


def test_hot_precopies_never_count() -> None:
    day = date(2026, 6, 10)
    regular = CopyRecord("nightly", at(day, 2))
    hot = CopyRecord("hot", at(day, 10), kind=CopyKind.MIGRATION, hot=True, migration_pending=True)
    result = plan([regular, hot], ONLY_DAILY)
    assert rules(result, "nightly") == {Rule.DAILY, Rule.LAST_SUCCESSFUL}
    assert result.reasons("hot") == (KeepReason(Rule.MIGRATION_PENDING),)
    closed = dataclasses.replace(hot, migration_pending=False)
    assert plan([regular, closed], ONLY_DAILY).forget == ("hot",)
    # A hot pre-copy alone is not "the last successful copy" either.
    assert plan([closed], ONLY_DAILY).forget == ("hot",)
    assert plan([closed, dataclasses.replace(closed, id="pin", pinned=True)]).kept_ids == {"pin"}


def test_reasons_are_accumulated_in_a_stable_order() -> None:
    copy = CopyRecord("only", at(date(2026, 3, 1)), kind=CopyKind.PRE_RESTORE, pinned=True)
    result = plan([copy], now=at(date(2026, 3, 2)))
    assert result.reasons("only") == (
        KeepReason(Rule.DAILY, "2026-03-01"),
        KeepReason(Rule.WEEKLY, "2026-W09"),
        KeepReason(Rule.MONTHLY, "2026-03"),
        KeepReason(Rule.LAST_SUCCESSFUL),
        KeepReason(Rule.PINNED),
        KeepReason(Rule.PRE_RESTORE),
    )
    assert result.reasons("unknown") == ()


def test_order_ties_on_time_are_broken_by_id() -> None:
    when = at(date(2026, 6, 10))
    result = plan([CopyRecord("b", when), CopyRecord("a", when)], ONLY_DAILY)
    assert result.kept_ids == {"b"} and result.forget == ("a",)


# --- time zones and DST --------------------------------------------------------------------


def test_days_are_local_days_not_utc_days() -> None:
    copies = [
        CopyRecord("evening", utc(2026, 1, 15, 22, 0)),  # 23:00 in Rome, 15 Jan
        CopyRecord("after-midnight", utc(2026, 1, 15, 23, 30)),  # 00:30 in Rome, 16 Jan
    ]
    result = plan(copies, ONLY_DAILY)
    assert result.reasons("evening") == (KeepReason(Rule.DAILY, "2026-01-15"),)
    assert result.reasons("after-midnight")[0] == KeepReason(Rule.DAILY, "2026-01-16")
    # In UTC the same two copies fall on one day.
    assert plan(copies, ONLY_DAILY, tz=UTC).forget == ("evening",)


def test_spring_forward_changes_the_offset() -> None:
    # Rome goes from UTC+1 to UTC+2 on 29 Mar 2026. A fixed +1 offset would merge b and c.
    copies = [
        CopyRecord("a", utc(2026, 3, 28, 22, 30)),  # 23:30 CET, 28 Mar
        CopyRecord("b", utc(2026, 3, 29, 21, 30)),  # 23:30 CEST, 29 Mar
        CopyRecord("c", utc(2026, 3, 29, 22, 30)),  # 00:30 CEST, 30 Mar
    ]
    result = plan(copies, ONLY_DAILY)
    periods = [result.reasons(i)[0].period for i in "abc"]
    assert periods == ["2026-03-28", "2026-03-29", "2026-03-30"]
    assert result.forget == ()


def test_fall_back_orders_by_instant_not_wall_clock() -> None:
    # 25 Oct 2026, Rome: 02:30 happens twice. The later instant is the copy of the day, even
    # though both have the same wall time and its id sorts first.
    first = CopyRecord("z-first", utc(2026, 10, 25, 0, 30))  # 02:30 CEST
    second = CopyRecord("a-second", utc(2026, 10, 25, 1, 30))  # 02:30 CET
    assert first.created_at.astimezone(ROME).time() == second.created_at.astimezone(ROME).time()
    result = plan([second, first], ONLY_DAILY)
    assert result.reasons("a-second")[0] == KeepReason(Rule.DAILY, "2026-10-25")
    assert result.forget == ("z-first",)


def test_week_and_month_boundaries_at_local_midnight_west_of_utc() -> None:
    # New York, UTC-5 after DST ends on 1 Nov 2026.
    sunday = CopyRecord("sun", at(date(2026, 11, 1), 23, 30, NEW_YORK))  # Monday in UTC
    monday = CopyRecord("mon", at(date(2026, 11, 2), 0, 30, NEW_YORK))
    jan = CopyRecord("jan", at(date(2026, 1, 31), 23, 30, NEW_YORK))  # 1 Feb in UTC
    policy = RetentionPolicy(daily=0, weekly=3, monthly=3)
    result = plan([sunday, monday, jan], policy, tz=NEW_YORK)
    assert result.reasons("sun") == (KeepReason(Rule.WEEKLY, "2026-W44"),)
    assert result.reasons("jan") == (
        KeepReason(Rule.WEEKLY, "2026-W05"),
        KeepReason(Rule.MONTHLY, "2026-01"),
    )
    assert KeepReason(Rule.WEEKLY, "2026-W45") in result.reasons("mon")
    assert plan([sunday, monday, jan], policy, tz=UTC).forget == ("sun",)


def test_east_of_utc_day_starts_before_utc_midnight() -> None:
    copies = [
        CopyRecord("x", utc(2026, 6, 30, 11, 0)),  # 23:00 NZST, 30 Jun
        CopyRecord("y", utc(2026, 6, 30, 13, 0)),  # 01:00 NZST, 1 Jul
    ]
    result = plan(copies, RetentionPolicy(daily=0, weekly=0, monthly=2), tz=AUCKLAND)
    assert result.reasons("x") == (KeepReason(Rule.MONTHLY, "2026-06"),)
    assert result.reasons("y")[0] == KeepReason(Rule.MONTHLY, "2026-07")


def test_iso_week_year_across_new_year() -> None:
    copies = [
        CopyRecord("2020-w53", at(date(2021, 1, 3))),  # Sunday of ISO week 2020-W53
        CopyRecord("2021-w01", at(date(2021, 1, 4))),
        CopyRecord("2025-w52", at(date(2025, 12, 28))),
        CopyRecord("2026-w01-a", at(date(2025, 12, 31))),  # ISO week 1 of 2026 starts 29 Dec
        CopyRecord("2026-w01-b", at(date(2026, 1, 4))),
    ]
    result = plan(copies, RetentionPolicy(daily=0, weekly=10, monthly=0))
    assert [result.reasons(i)[0].period for i in ("2020-w53", "2021-w01", "2025-w52")] == [
        "2020-W53",
        "2021-W01",
        "2025-W52",
    ]
    assert result.reasons("2026-w01-b")[0] == KeepReason(Rule.WEEKLY, "2026-W01")
    assert result.forget == ("2026-w01-a",)


# --- acceptance test P14: 8 simulated months -----------------------------------------------

P14_START, P14_END = date(2025, 10, 1), date(2026, 5, 31)
P14_CONFIRM = at(date(2026, 5, 30), 18, 0)  # the migration of 30 May is confirmed at 18:00
P14_NOW = at(date(2026, 5, 31), 12, 0)


def p14_missing(day: date) -> bool:
    return (
        day.month == 3  # a whole month without copies
        or day == date(2026, 4, 30)  # last day of April
        or date(2026, 5, 11) <= day <= date(2026, 5, 17)  # the whole ISO week 2026-W20
        or day in (date(2026, 5, 27), date(2026, 5, 28))  # two days in the last week
    )


def p14_history() -> list[CopyRecord]:
    """Nightly copies at 00:30 in Rome (the UTC date is the day before), with gaps and extras."""
    copies = []
    day = P14_START
    while day <= P14_END:
        if not p14_missing(day):
            copies.append(
                CopyRecord(
                    f"s-{day}",
                    at(day),
                    complete=day != date(2026, 5, 10),  # Sunday of W19: only an incomplete copy
                    pinned=day == date(2025, 10, 15),
                )
            )
        day += timedelta(days=1)
    copies += [
        CopyRecord("inc-2026-01-31", at(date(2026, 1, 31), 10), CopyKind.MANUAL, complete=False),
        CopyRecord("inc-2026-05-31", at(date(2026, 5, 31), 3), complete=False),
        CopyRecord("pre-2026-04-10", at(date(2026, 4, 10), 15), CopyKind.PRE_RESTORE),
        CopyRecord("pre-2026-05-20", at(date(2026, 5, 20), 15), CopyKind.PRE_RESTORE),
        CopyRecord("hot-2026-05-30", at(date(2026, 5, 30), 10), CopyKind.MIGRATION, hot=True),
    ]
    return sorted(copies, key=lambda c: c.created_at)


def with_migration_state(copies: list[CopyRecord], now: datetime) -> list[CopyRecord]:
    pending = now < P14_CONFIRM
    return [
        dataclasses.replace(c, migration_pending=pending) if c.kind == CopyKind.MIGRATION else c
        for c in copies
    ]


P14_EXPECTED = {
    "s-2026-05-31": {Rule.DAILY, Rule.WEEKLY, Rule.MONTHLY, Rule.LAST_SUCCESSFUL},
    "s-2026-05-30": {Rule.DAILY},
    "s-2026-05-29": {Rule.DAILY},
    "s-2026-05-26": {Rule.DAILY},
    "s-2026-05-25": {Rule.DAILY},
    "s-2026-05-24": {Rule.DAILY, Rule.WEEKLY},  # Sunday, 2026-W21
    "s-2026-05-23": {Rule.DAILY},
    "s-2026-05-09": {Rule.WEEKLY},  # 2026-W19: the incomplete Sunday does not count
    "s-2026-05-03": {Rule.WEEKLY},  # 2026-W18 (W20 has no copy)
    "s-2026-04-29": {Rule.MONTHLY},  # 30 Apr is missing
    "s-2026-02-28": {Rule.MONTHLY},  # March has no copy: months reach back to November
    "s-2026-01-31": {Rule.MONTHLY},  # the later incomplete manual copy does not count
    "s-2025-12-31": {Rule.MONTHLY},
    "s-2025-11-30": {Rule.MONTHLY},
    "s-2025-10-15": {Rule.PINNED},
    "pre-2026-05-20": {Rule.PRE_RESTORE},
}


def test_p14_eight_simulated_months() -> None:
    policy = RetentionPolicy()
    history = p14_history()
    assert len({c.created_at.astimezone(ROME).month for c in history}) == 7  # 8 months, no March

    # Run the policy after every new copy, as production does, and really drop what it forgets.
    stored: list[CopyRecord] = []
    for copy in history:
        now = copy.created_at + timedelta(minutes=1)
        stored = with_migration_state([*stored, copy], now)
        result = plan(stored, policy, now=now)
        check_invariants(stored, result)
        assert as_rule_map(result) == oracle(stored, policy, now, ROME)
        assert len(result.keep) <= 7 + 4 + 6 + 3
        stored = [c for c in stored if c.id in result.kept_ids]

    stored = with_migration_state(stored, P14_NOW)
    final = plan(stored, policy, now=P14_NOW)
    assert final.forget == ()
    assert as_rule_map(final) == P14_EXPECTED

    # One run over the whole, never pruned history reaches the same copies.
    one_shot = plan(with_migration_state(history, P14_NOW), policy, now=P14_NOW)
    assert as_rule_map(one_shot) == P14_EXPECTED
    assert final.keep == one_shot.keep


# --- seeded property tests -------------------------------------------------------------------

ZONES: list[tzinfo] = [UTC, ROME, NEW_YORK, AUCKLAND]


def random_copies(rng: random.Random, n_days: int, allow_hot: bool = True) -> list[CopyRecord]:
    start = utc(2025, 1, 1)
    copies = []
    for index in range(rng.randint(0, n_days)):
        kind = rng.choice(list(CopyKind))
        hot = allow_hot and kind == CopyKind.MIGRATION and rng.random() < 0.5
        created = start + timedelta(minutes=rng.randint(0, n_days * 24 * 60))
        copies.append(
            CopyRecord(
                f"c{index:04d}",
                created,
                kind=kind,
                complete=rng.random() > 0.2,
                pinned=rng.random() < 0.03,
                hot=hot,
                migration_pending=allow_hot and rng.random() < 0.3,
            )
        )
    return copies


def random_policy(rng: random.Random) -> RetentionPolicy:
    return RetentionPolicy(rng.randint(0, 10), rng.randint(0, 6), rng.randint(0, 8))


@pytest.mark.parametrize("seed", range(60))
def test_properties(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    copies = random_copies(rng, n_days=400)
    policy, tz = random_policy(rng), rng.choice(ZONES)
    now = utc(2026, 2, 1) + timedelta(days=rng.randint(0, 60))
    result = plan(copies, policy, now=now, tz=tz)

    check_invariants(copies, result)
    assert as_rule_map(result) == oracle(copies, policy, now, tz)
    # Input order does not matter.
    shuffled = copies[:]
    rng.shuffle(shuffled)
    assert plan(shuffled, policy, now=now, tz=tz) == result
    # Applying the plan is stable: running again on what is left forgets nothing.
    left = [c for c in copies if c.id in result.kept_ids]
    again = plan(left, policy, now=now, tz=tz)
    assert again.forget == () and again.keep == result.keep


@pytest.mark.parametrize("seed", range(15))
def test_pruning_after_each_copy_matches_one_run(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    history = sorted(random_copies(rng, n_days=250, allow_hot=False), key=lambda c: c.created_at)
    policy, tz = random_policy(rng), rng.choice(ZONES)
    stored: list[CopyRecord] = []
    for copy in history:
        stored.append(copy)
        result = plan(stored, policy, now=copy.created_at, tz=tz)
        stored = [c for c in stored if c.id in result.kept_ids]
    now = history[-1].created_at if history else NOW
    assert plan(stored, policy, now=now, tz=tz).keep == plan(history, policy, now=now, tz=tz).keep


# --- review: inputs that share one local time zone ---------------------------------------
# Python compares and adds aware datetimes with the SAME tzinfo by wall clock, ignoring fold.
# Expected values below are written by hand, not with the module's own ordering.


def test_same_zone_inputs_in_the_repeated_hour_order_by_instant() -> None:
    # 25 Oct 2026, Rome: 02:50 CEST (00:50 UTC) comes BEFORE 02:10 CET (01:10 UTC).
    earlier = CopyRecord("earlier", datetime(2026, 10, 25, 2, 50, tzinfo=ROME))
    later = CopyRecord("later", datetime(2026, 10, 25, 2, 10, fold=1, tzinfo=ROME))
    assert later.created_at.astimezone(UTC) == utc(2026, 10, 25, 1, 10)
    result = plan([earlier, later], ONLY_DAILY)
    assert result.reasons("later") == (
        KeepReason(Rule.DAILY, "2026-10-25"),
        KeepReason(Rule.LAST_SUCCESSFUL),
    )
    assert result.forget == ("earlier",)


def test_pre_restore_days_are_elapsed_time_also_with_local_inputs() -> None:
    # Created 20 Oct 2026 12:00 CEST = 10:00 UTC; 14 x 24 h later is 3 Nov 10:00 UTC, which is
    # 11:00 CET local: wall-clock arithmetic would keep the copy one hour too long.
    pre = CopyRecord("pre", datetime(2026, 10, 20, 12, 0, tzinfo=ROME), kind=CopyKind.PRE_RESTORE)
    newest = CopyRecord("newest", utc(2026, 11, 3))
    before_expiry = datetime(2026, 11, 3, 10, 59, tzinfo=ROME)  # 09:59 UTC
    after_expiry = datetime(2026, 11, 3, 11, 30, tzinfo=ROME)  # 10:30 UTC
    assert rules(plan([pre, newest], NOTHING, now=before_expiry), "pre") == {Rule.PRE_RESTORE}
    assert plan([pre, newest], NOTHING, now=after_expiry).forget == ("pre",)


def test_mixed_naive_and_aware_copies_raise_value_error() -> None:
    copies = [CopyRecord("a", utc(2026, 1, 1)), CopyRecord("b", datetime(2026, 1, 2))]
    with pytest.raises(ValueError, match="copy 'b'"):
        plan(copies)


def test_missing_time_zone_is_rejected() -> None:
    # astimezone(None) would silently use the host time zone.
    with pytest.raises(ValueError, match="tz"):
        plan([CopyRecord("a", utc(2026, 1, 1))], tz=None)  # type: ignore[arg-type]
