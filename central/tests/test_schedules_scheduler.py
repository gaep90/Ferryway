"""Backup rounds (stage 8): the scheduler. Due runs fire once, missed runs are skipped and
alerted (never started, no grace), stalls, clock steps, daylight-saving changes, the 100-run
cap, the startup check and the heartbeat ping of missed runs."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock, settings_store
from ferryway_central.db.models import AuditEntry
from ferryway_central.db.models_schedules import RunStatus, RunTrigger, ScheduleRun
from ferryway_central.schedule import model as sm
from tests.schedules_fixtures import FAILURE_URL, SUCCESS_URL, Env, idle, utc

# 02:30 in Europe/Rome in winter (CET, UTC+1) is 01:30 UTC.
DAY = utc(2027, 1, 12, 0, 0)
DUE = utc(2027, 1, 12, 1, 30)


@pytest.fixture
async def env(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Env]:
    e = Env(session_factory, DAY)
    previous = clock.set_source(lambda: e.now)
    try:
        yield e
    finally:
        await e.svc.close()
        clock.set_source(previous)


async def _stacks(env: Env) -> list:  # type: ignore[type-arg]
    node = await env.node()
    return [await env.stack(node, "app-example")]


async def ticks(env: Env, start, end, every: float = 10.0) -> None:  # type: ignore[no-untyped-def]
    at = start
    while at <= end:
        await env.tick(at)
        at += timedelta(seconds=every)


async def test_due_run_fires_once(env: Env) -> None:
    rid = await env.round(await _stacks(env))
    await env.tick(DAY)
    assert await env.runs() == []
    await env.tick(DUE - timedelta(seconds=5))
    await env.tick(DUE + timedelta(seconds=5))
    await env.tick(DUE + timedelta(seconds=15))
    await env.tick(DUE + timedelta(seconds=25))
    runs = await env.runs(rid)
    assert [(r.trigger_kind, r.planned_at) for r in runs] == [("scheduled", DUE)]
    assert runs[0].status == RunStatus.RUNNING.value
    assert len(env.backups.requests) == 1
    assert env.backups.requests[0]["kind"] == "scheduled"
    assert env.backups.requests[0]["schedule_id"] == rid
    assert env.alerts.of("round_skipped") == []


async def test_unique_index_refuses_a_second_fire(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race the pre-check cannot see (another process fired between the check and the
    insert): the unique index refuses the row inside a savepoint, and the rest of the fire
    transaction still commits (on PostgreSQL an error would otherwise abort all of it)."""
    rid = await env.round(await _stacks(env))
    await env.tick(DAY)

    def run() -> ScheduleRun:
        return ScheduleRun(
            schedule_id=rid,
            trigger_kind=RunTrigger.SCHEDULED.value,
            planned_at=DUE,
            status=RunStatus.RUNNING.value,
            requested_by="system",
            max_parallel_nodes=2,
        )

    async def blind(_db: AsyncSession, _run: ScheduleRun) -> bool:
        return False

    async with env.sessions() as db:
        assert await env.svc._insert_run(db, run()) is True
        await db.commit()
    monkeypatch.setattr(env.svc, "_scheduled_exists", blind)
    async with env.sessions() as db:
        assert await env.svc._insert_run(db, run()) is False  # the unique index
        await settings_store.set_value(db, sm.CHECKED_UNTIL, DUE)  # still writable
        await db.commit()
    assert len(await env.runs(rid)) == 1
    async with env.sessions() as db:
        assert await settings_store.get(db, sm.CHECKED_UNTIL) == DUE


async def test_created_or_enabled_after_the_time_does_not_fire(env: Env) -> None:
    await env.tick(DAY)
    await env.round(await _stacks(env), active_since=DUE + timedelta(seconds=30))
    await env.tick(DUE + timedelta(minutes=1))
    assert await env.runs() == []
    assert env.alerts.of("round_skipped") == []


async def test_disabled_round_does_not_fire(env: Env) -> None:
    await env.round(await _stacks(env), enabled=False)
    await env.tick(DAY)
    await env.tick(DUE + timedelta(seconds=5))
    assert await env.runs() == []


async def _restart(env: Env, at) -> None:  # type: ignore[no-untyped-def]
    """The central was off and starts again at ``at``: a new service, the startup check."""
    await env.svc.close()
    env.now = at
    env.new_service()
    await env.svc.startup()
    await idle(env.svc)


async def test_restart_after_the_time_skips_alerts_and_pings_failure_once(env: Env) -> None:
    rid = await env.round(await _stacks(env), success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    await env.tick(DAY)
    await _restart(env, DUE + timedelta(hours=1))
    runs = await env.runs(rid)
    assert [(r.status, r.reason, r.planned_at) for r in runs] == [
        (RunStatus.SKIPPED.value, sm.CENTRAL_OFF, DUE)
    ]
    assert env.alerts.of("round_skipped") == [("nightly-example", DUE)]
    assert env.pinger.calls == [(FAILURE_URL, False)]
    assert runs[0].ping_kind == "failure"
    assert (await env.run(runs[0].id)).ping_status == "sent"
    assert env.backups.requests == []
    async with env.sessions() as db:
        actions = list(await db.scalars(select(AuditEntry.action)))
    assert "schedule_run.skip" in actions
    # Later ticks change nothing.
    await env.tick(DUE + timedelta(hours=1, seconds=10))
    assert len(await env.runs(rid)) == 1
    assert len(env.pinger.calls) == 1


async def test_restart_one_minute_after_the_time_is_still_skipped(env: Env) -> None:
    rid = await env.round(await _stacks(env))
    await env.tick(DUE - timedelta(minutes=5))
    await _restart(env, DUE + timedelta(minutes=1))
    assert [(r.status, r.reason) for r in await env.runs(rid)] == [("skipped", "central_off")]
    assert env.backups.requests == []
    assert env.pinger.calls == []  # no failure URL set


async def test_several_missed_runs_ping_once(env: Env) -> None:
    rid = await env.round(await _stacks(env), failure_url=FAILURE_URL)
    await env.tick(DAY)
    await _restart(env, DUE + timedelta(days=3, hours=2))
    runs = await env.runs(rid)
    assert len(runs) == 4
    assert all(r.status == "skipped" for r in runs)
    assert env.pinger.calls == [(FAILURE_URL, False)]
    assert len(env.alerts.of("round_skipped")) == 4


async def test_stall_skips_with_central_stalled(env: Env) -> None:
    rid = await env.round(await _stacks(env))
    await env.tick(DUE - timedelta(seconds=60))
    await env.tick(DUE + timedelta(seconds=70))  # 130 s without a tick
    assert [(r.status, r.reason) for r in await env.runs(rid)] == [("skipped", "central_stalled")]
    assert env.backups.requests == []


async def test_long_tick_is_not_a_stall_and_bounds_lateness(env: Env) -> None:
    """The gap that makes a stall counts from the end of the previous tick: a tick slowed by
    many hand-overs does not skip the runs due meanwhile; a run more than 120 s late is
    missed, never started late."""
    rid = await env.round(await _stacks(env))
    engine = env.svc.engine
    real = engine.advance_all
    slow = {"seconds": 115.0}

    async def slow_advance(now):  # type: ignore[no-untyped-def]
        await real(now)
        env.advance(seconds=slow["seconds"])

    engine.advance_all = slow_advance  # type: ignore[method-assign]
    await env.tick(DUE - timedelta(seconds=60))  # ends at DUE + 55 s
    engine.advance_all = real  # type: ignore[method-assign]
    await env.tick(DUE + timedelta(seconds=65))
    assert [(r.status, r.reason) for r in await env.runs(rid)] == [("running", None)]
    # The next day a 200 s tick: the run found 150 s after its time is missed.
    next_due = DUE + timedelta(days=1)
    slow["seconds"] = 200.0
    engine.advance_all = slow_advance  # type: ignore[method-assign]
    await env.tick(next_due - timedelta(seconds=60))
    engine.advance_all = real  # type: ignore[method-assign]
    await env.tick(next_due + timedelta(seconds=150))
    runs = await env.runs(rid)
    assert [(r.planned_at, r.status, r.reason) for r in runs][1:] == [
        (next_due, "skipped", "central_stalled")
    ]
    assert len(env.backups.requests) == 1


async def test_clock_back_one_hour_fires_nothing_twice(env: Env) -> None:
    rid = await env.round(await _stacks(env))
    await env.tick(DAY)
    await env.tick(DUE - timedelta(seconds=5))
    await env.tick(DUE + timedelta(seconds=5))
    await env.tick(DUE + timedelta(seconds=15))
    await env.tick(DUE - timedelta(hours=1) + timedelta(seconds=25))  # NTP step back
    await ticks(env, DUE - timedelta(minutes=1), DUE + timedelta(minutes=1))
    assert len(await env.runs(rid)) == 1


async def test_missed_runs_capped_at_100_per_check(env: Env) -> None:
    rid = await env.round(await _stacks(env))
    await env.tick(DAY)
    await _restart(env, DUE + timedelta(days=150, hours=1))
    runs = await env.runs(rid)
    assert len(runs) == sm.MISSED_PER_CHECK
    # The most recent are kept.
    assert runs[-1].planned_at == utc(2027, 6, 11, 0, 30)  # 02:30 CEST
    assert runs[0].planned_at == DUE + timedelta(days=51)


async def test_rounds_on_time_only_for_an_alert_older_than_a_minute(env: Env) -> None:
    first = await env.round(await _stacks(env))
    node = await env.node("node-other")
    await env.round([await env.stack(node, "other-example")], name="later-example", at="02:31")
    await env.tick(DAY)
    await _restart(env, DUE + timedelta(seconds=30))  # 02:30 missed
    assert len(env.alerts.of("round_skipped")) == 1
    await env.tick(DUE + timedelta(seconds=60))  # 02:31 due, the alert is 30 s old
    assert env.alerts.of("rounds_on_time") == []
    assert len(await env.runs(first)) == 1
    # The next day both start on time: the alert is old now.
    next_day = DUE + timedelta(days=1)
    await ticks(env, next_day - timedelta(seconds=5), next_day + timedelta(seconds=70))
    assert len(env.alerts.of("rounds_on_time")) >= 1


async def test_checked_until_and_next_run_move_on(env: Env) -> None:
    rid = await env.round(await _stacks(env))
    await env.tick(DUE + timedelta(seconds=5))
    async with env.sessions() as db:
        assert await settings_store.get(db, sm.CHECKED_UNTIL) == DUE + timedelta(seconds=5)
        from ferryway_central.db.models_schedules import Schedule

        schedule = await db.get(Schedule, rid)
        assert schedule is not None
        assert schedule.next_run_at == DUE + timedelta(days=1)


async def test_setup_mode_does_nothing(env: Env) -> None:
    await env.round(await _stacks(env))
    env.rt.keys = None
    await env.tick(DUE + timedelta(seconds=5))
    assert await env.runs() == []


# --- daylight saving through the scheduler -------------------------------------------------


async def test_dst_gap_rome_fires_once_at_three(env: Env) -> None:
    env.now = utc(2027, 3, 27, 23, 0)
    rid = await env.round(await _stacks(env), active_since=env.now)
    await ticks(env, utc(2027, 3, 28, 0, 55), utc(2027, 3, 28, 1, 5))
    await ticks(env, utc(2027, 3, 28, 1, 25), utc(2027, 3, 28, 1, 35))
    runs = await env.runs(rid)
    assert [r.planned_at for r in runs] == [utc(2027, 3, 28, 1, 0)]  # 03:00 CEST
    assert all(r.status != "skipped" for r in runs)


async def test_dst_repeat_rome_fires_once_at_first(env: Env) -> None:
    env.now = utc(2027, 10, 30, 22, 0)
    rid = await env.round(await _stacks(env), active_since=env.now)
    await ticks(env, utc(2027, 10, 31, 0, 25), utc(2027, 10, 31, 0, 35))
    await ticks(env, utc(2027, 10, 31, 1, 25), utc(2027, 10, 31, 1, 35))
    runs = await env.runs(rid)
    assert [r.planned_at for r in runs] == [utc(2027, 10, 31, 0, 30)]  # 02:30 CEST


async def test_dst_lord_howe_half_hour_shift(env: Env) -> None:
    # Lord Howe: +11 in summer, +10:30 in winter; on 4 Apr 2027 02:00 goes back to 01:30.
    env.now = utc(2027, 4, 3, 10, 0)
    rid = await env.round(
        await _stacks(env), at="01:45", zone="Australia/Lord_Howe", active_since=env.now
    )
    # First 01:45 (+11) is 14:45 UTC on 3 Apr; the repeat (+10:30) would be 15:15 UTC.
    await ticks(env, utc(2027, 4, 3, 14, 40), utc(2027, 4, 3, 14, 50))
    await ticks(env, utc(2027, 4, 3, 15, 10), utc(2027, 4, 3, 15, 20))
    assert [r.planned_at for r in await env.runs(rid)] == [utc(2027, 4, 3, 14, 45)]


async def test_two_zones_due_at_the_same_instant(env: Env) -> None:
    node = await env.node()
    a = await env.stack(node, "rome-example")
    b = await env.stack(node, "ny-example")
    # 02:30 Europe/Rome (CET) is 01:30 UTC; 20:30 America/New_York (EST) the day before too.
    rome = await env.round([a], name="rome-example")
    ny = await env.round([b], name="ny-example", at="20:30", zone="America/New_York")
    await env.tick(DAY - timedelta(hours=3))
    await ticks(env, DUE - timedelta(seconds=10), DUE + timedelta(seconds=10))
    assert [r.planned_at for r in await env.runs(rome)] == [DUE]
    assert [r.planned_at for r in await env.runs(ny)] == [DUE]


async def test_success_url_never_called_for_missed_runs(env: Env) -> None:
    await env.round(await _stacks(env), success_url=SUCCESS_URL)
    await env.tick(DAY)
    await _restart(env, DUE + timedelta(hours=2))
    assert env.pinger.calls == []


async def test_recovery_hold_records_due_runs_and_refuses_run_now(env: Env) -> None:
    """Owner decision of 11 Dec: a central rebuilt from the catalog keeps the rounds suspended
    until an administrator confirms the old central is off. Runs due meanwhile are recorded
    skipped (never started late), alerted, and ping nothing."""
    from ferryway_central.schedule.service import ScheduleError

    rid = await env.round(await _stacks(env), success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    env.rt.recovery_hold.on = True
    await env.tick(DUE - timedelta(seconds=5))
    await env.tick(DUE + timedelta(seconds=5))
    runs = await env.runs(rid)
    assert [(r.status, r.reason, r.planned_at) for r in runs] == [
        (RunStatus.SKIPPED.value, sm.RECOVERY_HOLD, DUE)
    ]
    assert env.alerts.of("round_skipped") == [("nightly-example", DUE)]
    assert env.alerts.of("rounds_on_time") == []
    assert env.backups.requests == []
    assert env.pinger.calls == []
    with pytest.raises(ScheduleError) as err:
        await env.svc.run_now(rid, "system")
    assert (err.value.code, err.value.status) == (sm.RECOVERY_HOLD, 409)
    # Confirmed: the held run is not recovered late; "run now" works again.
    env.rt.recovery_hold.on = False
    await env.tick(DUE + timedelta(seconds=15))
    assert len(await env.runs(rid)) == 1
    await env.svc.run_now(rid, "system")
    await env.tick(DUE + timedelta(seconds=25))
    assert len(env.backups.requests) == 1


def test_run_audit_is_not_a_configuration_change() -> None:
    from ferryway_central.recovery.copier import is_config_change

    assert is_config_change("schedule_run.finish", "success") is False
    assert is_config_change("schedule_run.request", "success") is False
    assert is_config_change("schedule.update", "success") is True
