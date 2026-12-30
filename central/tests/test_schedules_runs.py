"""Backup rounds (stage 8): the run engine with a fake stage 6 service. Lanes and their order,
one operation per lane, the node cap, unreachable and reconnecting nodes, the hand-over checks,
stage 6 refusals, the queue deadline, the stale-lock retry, unknown outcomes and late results,
cancel, crashes during the hand-over, the startup after a restart, the end of a run (status,
summary, ping, hooks) and the purge."""

import asyncio
import random
from collections.abc import Iterable, Iterator
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock, settings_store
from ferryway_central.db.models import AuditEntry, Node, Operation, Stack
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.db.models_schedules import (
    Schedule,
    ScheduleItem,
    ScheduleRun,
    ScheduleRunItem,
    ScheduleScope,
)
from ferryway_central.schedule import model as sm
from ferryway_central.schedule import service as schedule_service
from ferryway_central.schedule.alerting import PingOutcome
from ferryway_central.schedule.finish import FinishedRun
from ferryway_central.schedule.runs import dispatch_allowed
from tests.schedules_fixtures import FAILURE_URL, SUCCESS_URL, Env, idle, utc

NOW = utc(2027, 1, 12, 9, 0)
CAP_SEEDS = 20
"""Seeded completion orders of the cap test (each one a full run through the database)."""


@pytest.fixture
async def env(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Env]:
    e = Env(session_factory, NOW)
    previous = clock.set_source(lambda: e.now)
    try:
        yield e
    finally:
        await e.svc.close()
        clock.set_source(previous)


async def start(env: Env, schedule_id: UUID) -> UUID:
    """A manual run, started by one tick."""
    run_id = await env.svc.run_now(schedule_id, "system")
    await env.tick()
    return run_id


async def states(env: Env, run_id: UUID) -> list[tuple[str, str, str | None]]:
    return [(i.stack_name, i.state, i.reason) for i in await env.items(run_id)]


async def op_of(env: Env, run_id: UUID, name: str) -> UUID:
    for item in await env.items(run_id):
        if item.stack_name == name:
            assert item.operation_id is not None, (name, item.state)
            return item.operation_id
    raise AssertionError(name)


async def finish(
    env: Env, run_id: UUID, name: str, status: str = "succeeded", **kw: object
) -> None:
    op = await op_of(env, run_id, name)
    await env.backups.set(op, status, **kw)  # type: ignore[arg-type]
    env.advance(seconds=10)
    await env.tick()


# --- lanes, order, cap ----------------------------------------------------------------------


async def test_lanes_by_node_one_operation_per_lane(env: Env) -> None:
    a, b = await env.node("node-a"), await env.node("node-b")
    stacks = [
        await env.stack(a, "a1"),
        await env.stack(b, "b1"),
        await env.stack(a, "a2"),
    ]
    rid = await env.round(stacks)
    run_id = await start(env, rid)
    lanes = await env.lanes(run_id)
    assert [(lane.node_name, lane.state) for lane in lanes] == [
        ("node-a", "active"),
        ("node-b", "active"),
    ]
    assert await states(env, run_id) == [
        ("a1", "queued", None),
        ("b1", "queued", None),
        ("a2", "pending", None),
    ]
    await env.tick()
    assert len(env.backups.requests) == 2  # a2 waits for a1
    await finish(env, run_id, "a1")
    assert [s for _, s, _ in await states(env, run_id)] == ["succeeded", "queued", "queued"]
    await finish(env, run_id, "a2")
    await finish(env, run_id, "b1")
    run = await env.run(run_id)
    assert run.status == "succeeded"
    assert (run.count_succeeded, run.trigger_kind) == (3, "manual")
    assert [r["kind"] for r in env.backups.requests] == ["manual"] * 3


async def test_cap_holds_for_random_completion_orders(env: Env) -> None:
    nodes = [await env.node(f"node-{i}") for i in range(5)]
    stacks = []
    for i, node in enumerate(nodes):
        stacks += [await env.stack(node, f"s{i}-0"), await env.stack(node, f"s{i}-1")]
    rid = await env.round(stacks)
    for seed in range(CAP_SEEDS):
        rng = random.Random(seed)  # noqa: S311 - test order, not a secret
        run_id = await start(env, rid)
        assert len({o.node_id for o in await env.open_ops()}) == 2, seed  # the cap is used
        for _ in range(100):
            open_ops = await env.open_ops()
            nodes_busy = {o.node_id for o in open_ops}
            assert len(nodes_busy) <= 2, seed
            per_node = [o.node_id for o in open_ops]
            assert len(per_node) == len(nodes_busy), seed  # one per node
            if not open_ops:
                break
            await env.backups.set(rng.choice(open_ops).id, "succeeded")
            await env.tick()
        run = await env.run(run_id)
        assert run.status == "succeeded", seed
        assert run.count_succeeded == 10


async def test_lane_order_follows_the_round(env: Env) -> None:
    nodes = [await env.node(f"node-{i}") for i in range(3)]
    stacks = [await env.stack(nodes[2], "first"), await env.stack(nodes[0], "second")]
    stacks.append(await env.stack(nodes[1], "third"))
    rid = await env.round(stacks)

    async with env.sessions() as db:
        await settings_store.set_value(db, sm.MAX_PARALLEL_NODES, 1)
        await db.commit()
    run_id = await start(env, rid)
    assert [s for _, s, _ in await states(env, run_id)] == ["queued", "pending", "pending"]
    await finish(env, run_id, "first")
    assert [s for _, s, _ in await states(env, run_id)] == ["succeeded", "queued", "pending"]


# --- nodes ----------------------------------------------------------------------------------


async def test_unreachable_node_at_start_skips_its_lane(env: Env) -> None:
    a = await env.node("node-a")
    c = await env.node("node-c", up=False)
    rid = await env.round([await env.stack(a, "a1"), await env.stack(c, "c1")])
    run_id = await start(env, rid)
    assert await states(env, run_id) == [
        ("a1", "queued", None),
        ("c1", "skipped", "node_unreachable"),
    ]
    assert env.alerts.of("node_unreachable") == [("node-c", ["c1"])]
    assert env.alerts.of("node_back") == [a]
    await finish(env, run_id, "a1")
    assert (await env.run(run_id)).status == "partial"


async def test_reconnecting_node_waits_then_runs(env: Env) -> None:
    a = await env.node("node-a", up=False)
    env.rt.channels.frames[a] = env.now - timedelta(seconds=30)
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await start(env, rid)
    assert await states(env, run_id) == [("a1", "pending", None)]
    env.rt.channels.up.add(a)
    env.advance(seconds=20)
    await env.tick()
    assert await states(env, run_id) == [("a1", "queued", None)]


async def test_reconnecting_node_past_90_s_is_unreachable(env: Env) -> None:
    a = await env.node("node-a", up=False)
    env.rt.channels.frames[a] = env.now - timedelta(seconds=30)
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await start(env, rid)
    env.advance(seconds=61)
    await env.tick()
    assert await states(env, run_id) == [("a1", "skipped", "node_unreachable")]
    assert (await env.run(run_id)).status == "failed"


async def test_unreachable_at_hand_over_skips_the_rest_of_the_lane(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, n) for n in ("a1", "a2", "a3")])
    run_id = await start(env, rid)
    env.rt.channels.up.discard(a)
    await finish(env, run_id, "a1")
    assert await states(env, run_id) == [
        ("a1", "succeeded", None),
        ("a2", "skipped", "node_unreachable"),
        ("a3", "skipped", "node_unreachable"),
    ]
    assert env.alerts.of("node_unreachable") == [("node-a", ["a2", "a3"])]


# --- hand-over checks -----------------------------------------------------------------------


async def _two(env: Env, suffix: str = "") -> tuple[UUID, UUID, list[UUID]]:
    a = await env.node(f"node-a{suffix}")
    stacks = [await env.stack(a, "a1"), await env.stack(a, "a2")]
    rid = await env.round(stacks, name=f"round{suffix}-example")
    return rid, await start(env, rid), stacks


async def test_check_disabled_round_skips_scheduled_items(env: Env) -> None:
    a = await env.node("node-a")
    stacks = [await env.stack(a, "a1"), await env.stack(a, "a2")]
    # 10:00 Rome is 09:00 UTC (NOW).
    rid = await env.round(stacks, at="10:00", active_since=NOW - timedelta(hours=1))
    await env.tick(NOW - timedelta(seconds=5))
    await env.tick(NOW + timedelta(seconds=5))
    (run,) = await env.runs(rid)
    assert run.trigger_kind == "scheduled"
    async with env.sessions() as db:
        await db.execute(update(Schedule).values(enabled=False))
        await db.commit()
    # The queued operation of a1 may no longer go out; a2 is never handed over.
    async with env.sessions() as db:
        op = await db.get(Operation, await op_of(env, run.id, "a1"))
        assert op is not None
        assert await dispatch_allowed(db, op) is False
    await env.backups.set(op.id, "skipped", reason="round_inactive")
    await env.tick(NOW + timedelta(seconds=15))
    assert await states(env, run.id) == [
        ("a1", "skipped", "schedule_disabled"),
        ("a2", "skipped", "schedule_disabled"),
    ]
    assert (await env.run(run.id)).status == "failed"


async def test_check_round_deleted_and_item_removed(env: Env) -> None:
    _, run_id, stacks = await _two(env)
    async with env.sessions() as db:
        await db.execute(ScheduleItem.__table__.delete().where(ScheduleItem.stack_id == stacks[1]))
        await db.commit()
    await finish(env, run_id, "a1")
    assert (await states(env, run_id))[1] == ("a2", "skipped", "removed_from_schedule")

    rid2, run2, _ = await _two(env, "2")
    async with env.sessions() as db:
        await db.execute(update(Schedule).where(Schedule.id == rid2).values(deleted_at=env.now))
        await db.commit()
    await finish(env, run2, "a1")
    assert (await states(env, run2))[1] == ("a2", "skipped", "schedule_deleted")


async def test_check_stack_missing_moved_and_restore(env: Env) -> None:
    a, b = await env.node("node-a"), await env.node("node-b")
    stacks = [await env.stack(a, n) for n in ("a1", "a2", "a3", "a4")]
    rid = await env.round(stacks)
    run_id = await start(env, rid)
    async with env.sessions() as db:
        await db.execute(update(Stack).where(Stack.id == stacks[1]).values(status="missing"))
        await db.execute(update(Stack).where(Stack.id == stacks[2]).values(node_id=b))
        db.add(
            Operation(
                type="restore",
                node_id=a,
                stack_id=stacks[3],
                status="running",
                requested_by="system",
                deadline_at=env.now + timedelta(hours=1),
            )
        )
        await db.commit()
    await finish(env, run_id, "a1")
    assert await states(env, run_id) == [
        ("a1", "succeeded", None),
        ("a2", "skipped", "stack_missing"),
        ("a3", "skipped", "stack_moved"),
        ("a4", "skipped", "restore_in_progress"),
    ]
    assert env.alerts.of("backup_skipped") == [
        ("a2", "skipped_stack_missing"),
        ("a3", "skipped_stack_moved"),
        ("a4", "skipped_restore_in_progress"),
    ]


async def test_refusals_of_stage_6(env: Env) -> None:
    a = await env.node("node-a")
    stacks = [await env.stack(a, n) for n in ("busy", "unknown", "restore")]
    env.backups.refuse = {
        stacks[0]: "backup_already_queued",
        stacks[1]: "outcome_unknown",
        stacks[2]: "restore_in_progress",
    }
    rid = await env.round(stacks)
    run_id = await start(env, rid)
    assert await states(env, run_id) == [
        ("busy", "skipped", "stack_busy"),
        ("unknown", "skipped", "outcome_unknown"),
        ("restore", "skipped", "restore_in_progress"),
    ]
    run = await env.run(run_id)
    assert (run.status, run.count_skipped) == ("failed", 3)
    assert [r for _, r in env.alerts.of("backup_skipped")] == [
        "skipped_stack_busy",
        "skipped_outcome_unknown",
        "skipped_restore_in_progress",
    ]


async def test_overlapping_runs_skip_busy_stacks(env: Env) -> None:
    a = await env.node("node-a")
    stack = await env.stack(a, "a1")
    rid = await env.round([stack], at="10:00", active_since=NOW - timedelta(hours=1))
    await env.tick(NOW - timedelta(seconds=5))
    await env.tick(NOW + timedelta(seconds=5))
    env.backups.refuse = {stack: "backup_already_queued"}  # stage 6: still open
    await env.tick(NOW + timedelta(days=1, seconds=-5))
    await env.tick(NOW + timedelta(days=1, seconds=5))
    first, second = await env.runs(rid)
    assert (await states(env, first.id))[0][1] == "queued"
    assert await states(env, second.id) == [("a1", "skipped", "stack_busy")]


async def test_queue_deadline_is_the_round_wait(env: Env) -> None:
    _, run_id, _ = await _two(env)
    (first,) = env.backups.requests[:1]
    async with env.sessions() as db:
        op = await db.get(Operation, first["op"])
        assert op is not None
        assert op.deadline_at == NOW + timedelta(minutes=60)
    await env.backups.set(op.id, "skipped", reason="queue_expired")
    env.advance(seconds=10)
    await env.tick()
    assert (await states(env, run_id))[0] == ("a1", "skipped", "queue_expired")
    assert ("a1", "skipped_queue_expired") in env.alerts.of("backup_skipped")


async def test_stale_lock_retry_is_followed(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")], success_url=SUCCESS_URL)
    run_id = await start(env, rid)
    first = await op_of(env, run_id, "a1")
    await env.backups.set(first, "failed", reason="preflight_locked")
    env.advance(seconds=10)
    await env.tick()
    assert await states(env, run_id) == [("a1", "running", None)]  # waits for the retry
    retry, _ = await env.backups.request(
        (await env.items(run_id))[0].stack_id,  # type: ignore[arg-type]
        "system",
        schedule_id=rid,
        retry_of=first,
    )
    async with env.sessions() as db:
        op = await db.get(Operation, retry)
        assert op is not None
        assert await dispatch_allowed(db, op) is True  # owner found through retry_of
    await env.tick()
    (item,) = await env.items(run_id)
    assert (item.operation_id, item.first_operation_id) == (retry, first)
    await env.backups.set(retry, "succeeded")
    await env.tick()
    run = await env.run(run_id)
    assert run.status == "succeeded"
    assert env.pinger.calls == [(SUCCESS_URL, True)]


async def test_stale_lock_without_retry_fails_after_two_minutes(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await start(env, rid)
    await env.backups.set(await op_of(env, run_id, "a1"), "failed", reason="preflight_locked")
    env.advance(seconds=121)
    await env.tick()
    assert await states(env, run_id) == [("a1", "failed", "preflight_locked")]


async def test_unknown_then_late_result(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round(
        [await env.stack(a, "a1"), await env.stack(a, "a2")],
        success_url=SUCCESS_URL,
        failure_url=FAILURE_URL,
    )
    run_id = await start(env, rid)
    a1 = await op_of(env, run_id, "a1")
    await env.backups.set(a1, "unknown")
    env.advance(seconds=10)
    await env.tick()
    # The lane moves on (the stage 6 node lock keeps the next one waiting in the queue).
    assert [s for _, s, _ in await states(env, run_id)] == ["unknown", "queued"]
    await finish(env, run_id, "a2")
    assert (await env.run(run_id)).status == "running"
    env.advance(minutes=59)
    await env.tick()
    assert (await env.run(run_id)).status == "running"
    env.advance(minutes=2)
    await env.tick()
    run = await env.run(run_id)
    assert (run.status, run.count_unknown) == ("partial", 1)
    assert env.pinger.calls == [(FAILURE_URL, False)]
    assert len(env.alerts.of("summary")) == 1
    await env.backups.set(a1, "succeeded")
    await env.tick()
    item = (await env.items(run_id))[0]
    assert (item.state, item.late) == ("succeeded", True)
    assert (await env.run(run_id)).status == "partial"
    assert len(env.alerts.of("summary")) == 1
    assert env.pinger.calls == [(FAILURE_URL, False)]


async def test_unknown_last_item_keeps_the_slot_while_its_node_may_work(env: Env) -> None:
    """The cap of nodes working together (owner decision of 10 Dec) counts a lane whose last
    operation is ``unknown`` while its node is reachable or reconnecting; past the reconnect
    allowance the slot goes to the next lane."""
    nodes = [await env.node(f"node-{n}") for n in ("a", "b", "c")]
    stacks = [await env.stack(node, f"{name}1") for node, name in zip(nodes, "abc", strict=True)]
    rid = await env.round(stacks)
    run_id = await start(env, rid)
    assert [lane.state for lane in await env.lanes(run_id)] == ["active", "active", "waiting"]
    # Node A's channel drops: its operation is unknown, the node may still be copying.
    await env.backups.set(await op_of(env, run_id, "a1"), "unknown")
    env.rt.channels.up.discard(nodes[0])
    env.rt.channels.frames[nodes[0]] = env.now
    await env.tick(env.advance(seconds=10))
    assert [lane.state for lane in await env.lanes(run_id)] == ["active", "active", "waiting"]
    # It reconnects and its Resync says the copy still runs: the lane still holds the slot.
    env.rt.channels.up.add(nodes[0])
    await env.backups.set(await op_of(env, run_id, "a1"), "running")
    await env.tick(env.advance(seconds=10))
    assert [lane.state for lane in await env.lanes(run_id)] == ["active", "active", "waiting"]
    # Unknown again and the node stays away past 90 s: the slot is given up.
    await env.backups.set(await op_of(env, run_id, "a1"), "unknown")
    env.rt.channels.up.discard(nodes[0])
    env.rt.channels.frames[nodes[0]] = env.now
    await env.tick(env.advance(seconds=10))
    assert [lane.state for lane in await env.lanes(run_id)][2] == "waiting"
    await env.tick(env.advance(seconds=95))
    assert [lane.state for lane in await env.lanes(run_id)] == ["done", "active", "active"]
    assert len({o.node_id for o in await env.open_ops()}) == 2


async def test_unknown_requeued_by_stage_6_then_expired(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await start(env, rid)
    op = await op_of(env, run_id, "a1")
    await env.backups.set(op, "unknown")
    await env.tick()
    await env.backups.set(op, "pending")  # never journaled: back in the queue, same id
    await env.tick()
    assert await states(env, run_id) == [("a1", "queued", None)]
    await env.backups.set(op, "skipped", reason="queue_expired")
    env.advance(hours=2)
    await env.tick()
    assert await states(env, run_id) == [("a1", "skipped", "queue_expired")]


async def test_incomplete_copy_makes_the_round_not_succeeded(env: Env) -> None:
    """Owner decision of 11 Dec: a copy with unreadable files makes the round not succeeded,
    so the success heartbeat is not sent."""
    a = await env.node("node-a")
    stacks = [await env.stack(a, "a1"), await env.stack(a, "a2")]
    rid = await env.round(stacks, success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    run_id = await start(env, rid)
    await finish(env, run_id, "a1", complete=False, downtime_ms=42_000)
    await finish(env, run_id, "a2")
    item = (await env.items(run_id))[0]
    assert (item.state, item.complete, item.downtime_s, item.duration_s) == (
        "succeeded",
        False,
        42,
        30,
    )
    run = await env.run(run_id)
    assert (run.status, run.count_succeeded, run.count_failed) == ("partial", 1, 1)
    assert env.pinger.calls == [(FAILURE_URL, False)]
    (summary,) = env.alerts.of("summary")
    assert summary[1:4] == (1, 1, 0)
    assert summary[5][0].outcome == "incomplete"
    assert summary[5][0].downtime_s == 42
    # Only incomplete copies: the run failed, and only the failure address is called.
    env.pinger.calls.clear()
    rid2 = await env.round(
        [await env.stack(a, "a3")],
        name="second-example",
        success_url=SUCCESS_URL,
        failure_url=FAILURE_URL,
    )
    run2 = await start(env, rid2)
    await finish(env, run2, "a3", complete=False)
    run = await env.run(run2)
    assert (run.status, run.count_succeeded, run.count_failed) == ("failed", 0, 1)
    assert env.pinger.calls == [(FAILURE_URL, False)]
    # Without a failure address nothing is called: never the success address.
    env.pinger.calls.clear()
    rid3 = await env.round(
        [await env.stack(a, "a4")], name="third-example", success_url=SUCCESS_URL
    )
    run3 = await start(env, rid3)
    await finish(env, run3, "a4", complete=False)
    assert (await env.run(run3)).status == "failed"
    assert env.pinger.calls == []


async def test_success_without_a_copy_makes_the_round_not_succeeded(env: Env) -> None:
    """A backup that succeeded with no copy recorded (the node reported a malformed or another
    copy's snapshot id) never sends the success heartbeat."""
    a = await env.node("node-a")
    stacks = [await env.stack(a, "a1"), await env.stack(a, "a2")]
    rid = await env.round(stacks, success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    run_id = await start(env, rid)
    await finish(env, run_id, "a1", copy=False)
    await finish(env, run_id, "a2")
    item = (await env.items(run_id))[0]
    assert (item.state, item.complete) == ("succeeded", None)
    run = await env.run(run_id)
    assert (run.status, run.count_succeeded, run.count_failed) == ("partial", 1, 1)
    assert env.pinger.calls == [(FAILURE_URL, False)]
    (summary,) = env.alerts.of("summary")
    assert summary[5][0].outcome == "failed"


# --- cancel ---------------------------------------------------------------------------------


async def test_cancel_run(env: Env) -> None:
    a, b = await env.node("node-a"), await env.node("node-b")
    stacks = [await env.stack(a, "a1"), await env.stack(b, "b1"), await env.stack(a, "a2")]
    rid = await env.round(stacks, success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    run_id = await start(env, rid)
    b1 = await op_of(env, run_id, "b1")
    await env.backups.set(b1, "running")
    await env.svc.cancel_run(run_id)
    # a1 queued: cancelled through stage 6; b1 running: untouched; a2 pending: cancelled.
    assert b1 not in env.backups.cancelled
    await env.tick()
    assert [s for _, s, _ in await states(env, run_id)] == ["cancelled", "running", "cancelled"]
    await env.backups.set(b1, "succeeded")
    await env.tick()
    run = await env.run(run_id)
    assert run.status == "cancelled"
    assert env.pinger.calls == []
    assert len(env.alerts.of("summary")) == 1


# --- dispatch_allowed -----------------------------------------------------------------------


async def test_dispatch_allowed_rules(env: Env) -> None:
    a = await env.node("node-a")
    stack = await env.stack(a, "a1")
    rid = await env.round([stack])
    async with env.sessions() as db:
        manual = Operation(
            type="backup",
            node_id=a,
            stack_id=stack,
            status="pending",
            requested_by="system",
            deadline_at=NOW,
        )
        orphan = Operation(
            type="backup",
            node_id=a,
            stack_id=stack,
            status="pending",
            requested_by="system",
            deadline_at=NOW,
            schedule_id=rid,
        )
        assert await dispatch_allowed(db, manual) is True
        assert await dispatch_allowed(db, orphan) is False  # a round, no run item
    # Being handed over: the operation exists before the item stores its id.
    run_id = await env.svc.run_now(rid, "system")
    async with env.sessions() as db:
        await env.svc.engine._start(db, await db.get(ScheduleRun, run_id), env.now)  # type: ignore[arg-type]
        await db.execute(
            update(ScheduleRunItem).values(state="handing_over", handed_over_at=env.now)
        )
        await db.commit()
    async with env.sessions() as db:
        assert await dispatch_allowed(db, orphan) is True
        await db.execute(update(ScheduleRun).values(cancel_requested_at=env.now))
        assert await dispatch_allowed(db, orphan) is False


# --- crashes and restart --------------------------------------------------------------------


async def test_lost_hand_over_answer_is_adopted(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    env.backups.fail_after_create = True
    run_id = await start(env, rid)
    # The request raised after committing the operation: the item stays handing_over and
    # the operation may be dispatched meanwhile (it has an owner).
    (item,) = await env.items(run_id)
    assert (item.state, item.operation_id) == ("handing_over", None)
    op_id = env.backups.requests[0]["op"]
    async with env.sessions() as db:
        op = await db.get(Operation, op_id)
        assert op is not None
        assert await dispatch_allowed(db, op) is True
    env.backups.fail_after_create = False
    await env.tick()
    assert (await env.items(run_id))[0].state == "handing_over"  # younger than a minute
    env.advance(seconds=61)
    await env.tick()
    (item,) = await env.items(run_id)
    assert (item.state, item.operation_id) == ("queued", op_id)
    assert len(env.backups.requests) == 1  # adopted, never requested twice
    assert env.alerts.of("backup_skipped") == []
    await finish(env, run_id, "a1")
    assert (await env.run(run_id)).status == "succeeded"

    # A crash between transactions 1 and 3 also leaves handing_over: adopted the same way.
    rid2 = await env.round([await env.stack(a, "a2")], name="second-example")
    run2 = await env.svc.run_now(rid2, "system")
    async with env.sessions() as db:
        run = await db.get(ScheduleRun, run2)
        assert run is not None
        await env.svc.engine._start(db, run, env.now)
        await db.execute(
            update(ScheduleRunItem)
            .where(ScheduleRunItem.run_id == run2)
            .values(state="handing_over", handed_over_at=env.now)
        )
        await db.commit()
    stack2 = (await env.items(run2))[0].stack_id
    assert stack2 is not None
    op_id, _ = await env.backups.request(stack2, "system", schedule_id=rid2)
    await env.tick()
    assert (await env.items(run2))[0].state == "handing_over"  # younger than a minute
    env.advance(seconds=61)
    await env.tick()
    (item,) = await env.items(run2)
    assert (item.state, item.operation_id) == ("queued", op_id)


async def test_request_error_without_operation_skips_once(env: Env) -> None:
    """``request`` raised before creating anything: after the adoption finds nothing, the item
    ends ``request_failed`` (alerted) instead of being handed over again every minute."""
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    env.backups.fail_before_create = True
    run_id = await start(env, rid)
    assert [s for _, s, _ in await states(env, run_id)] == ["handing_over"]
    env.advance(seconds=61)
    await env.tick()
    assert await states(env, run_id) == [("a1", "skipped", "request_failed")]
    assert env.alerts.of("backup_skipped") == [("a1", "skipped_request_failed")]
    assert env.backups.requests == []
    assert (await env.run(run_id)).status == "failed"


async def test_hand_over_without_operation_goes_back_to_pending(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await env.svc.run_now(rid, "system")
    async with env.sessions() as db:
        run = await db.get(ScheduleRun, run_id)
        assert run is not None
        await env.svc.engine._start(db, run, env.now)
        await db.execute(
            update(ScheduleRunItem).values(state="handing_over", handed_over_at=env.now)
        )
        await db.commit()
    env.advance(seconds=61)
    await env.tick()
    # Back to pending, then handed over again in the same tick.
    assert [s for _, s, _ in await states(env, run_id)] == ["queued"]
    assert len(env.backups.requests) == 1


async def test_restart_interrupts_running_runs(env: Env) -> None:
    a, b = await env.node("node-a"), await env.node("node-b")
    stacks = [
        await env.stack(a, "a1"),
        await env.stack(b, "b1"),
        await env.stack(a, "a2"),
    ]
    rid = await env.round(stacks)
    run_id = await start(env, rid)
    b1 = await op_of(env, run_id, "b1")
    await env.backups.set(b1, "running")
    a1 = await op_of(env, run_id, "a1")
    await env.svc.close()
    # The central restarts: stage 6 makes the running backup unknown.
    await env.backups.set(b1, "unknown")
    env.advance(minutes=5)
    env.new_service()
    await env.svc.startup()
    run = await env.run(run_id)
    assert run.interrupted_at == env.now
    assert await states(env, run_id) == [
        ("a1", "skipped", "central_restarted"),
        ("b1", "unknown", None),
        ("a2", "skipped", "central_restarted"),
    ]
    assert a1 in env.backups.cancelled
    assert b1 not in env.backups.cancelled
    assert [r for _, r in env.alerts.of("backup_skipped")] == ["skipped_central_restarted"] * 2
    # The unknown one is followed; a later requeue is refused.
    async with env.sessions() as db:
        op = await db.get(Operation, b1)
        assert op is not None
        assert await dispatch_allowed(db, op) is False
    await env.backups.set(b1, "succeeded")
    await env.tick()
    assert (await env.run(run_id)).status == "partial"


# --- end of run -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcomes", "status", "ping"),
    [
        (["succeeded", "succeeded"], "succeeded", [(SUCCESS_URL, True)]),
        (["succeeded", "failed"], "partial", [(FAILURE_URL, False)]),
        (["failed", "failed"], "failed", [(FAILURE_URL, False)]),
    ],
)
async def test_ping_matrix(env: Env, outcomes: list[str], status: str, ping: list[object]) -> None:
    _, run_id, _ = await _set_urls(env, success=True, failure=True)
    for name, outcome in zip(("a1", "a2"), outcomes, strict=True):
        await finish(env, run_id, name, outcome, reason=None if outcome == "succeeded" else "x")
    run = await env.run(run_id)
    assert run.status == status
    assert env.pinger.calls == ping
    assert run.ping_status == "sent"


async def _set_urls(env: Env, *, success: bool, failure: bool) -> tuple[UUID, UUID, list[UUID]]:
    a = await env.node("node-a")
    stacks = [await env.stack(a, "a1"), await env.stack(a, "a2")]
    rid = await env.round(
        stacks,
        success_url=SUCCESS_URL if success else None,
        failure_url=FAILURE_URL if failure else None,
    )
    return rid, await start(env, rid), stacks


async def test_no_urls_no_ping_and_failed_ping_recorded(env: Env) -> None:
    _, run_id, _ = await _set_urls(env, success=False, failure=False)
    await finish(env, run_id, "a1", "failed", reason="x")
    await finish(env, run_id, "a2")
    run = await env.run(run_id)
    assert (run.status, run.ping_status, env.pinger.calls) == ("partial", "none", [])

    env.pinger.result = PingOutcome(True, False, 4, "timeout")
    rid2 = await env.round(
        [await env.stack(await env.node("node-z"), "z1")],
        name="z-example",
        success_url=SUCCESS_URL,
    )
    run2 = await start(env, rid2)
    await finish(env, run2, "z1")
    run = await env.run(run2)
    assert (run.ping_status, run.ping_error, run.ping_attempts) == ("failed", "timeout", 4)


async def test_default_ping_sender_never_records_sent(env: Env) -> None:
    from ferryway_central.schedule.alerting import unwired_ping

    env.rt.round_ping = unwired_ping  # type: ignore[assignment]
    _, run_id, _ = await _set_urls(env, success=True, failure=False)
    await finish(env, run_id, "a1")
    await finish(env, run_id, "a2")
    run = await env.run(run_id)
    assert (run.ping_status, run.ping_error) == ("failed", "unavailable")


async def test_summary_counts_and_cap(env: Env) -> None:
    a = await env.node("node-a")
    stacks = [await env.stack(a, f"s{i:02d}") for i in range(55)]
    env.backups.refuse = {s: "backup_already_queued" for s in stacks[1:]}
    rid = await env.round(stacks)
    run_id = await start(env, rid)
    await finish(env, run_id, "s00", downtime_ms=3000)
    ((name, ok, failed, skipped, _, lines),) = env.alerts.of("summary")
    assert (name, ok, failed, skipped) == ("nightly-example", 1, 0, 54)
    assert len(lines) == sm.SUMMARY_MAX_STACKS
    assert (lines[0].name, lines[0].outcome, lines[0].downtime_s) == ("s00", "succeeded", 3)
    assert lines[1].outcome == "skipped"


async def test_hooks_once_in_order_and_after_restart(env: Env) -> None:
    calls: list[tuple[str, FinishedRun]] = []

    async def first(done: FinishedRun) -> None:
        calls.append(("retention", done))
        raise RuntimeError("a failing hook does not stop the next")

    async def second(done: FinishedRun) -> None:
        calls.append(("catalog", done))

    env.svc.after_run(first)
    env.svc.after_run(second)
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1"), await env.stack(a, "a2")])
    run_id = await start(env, rid)
    await finish(env, run_id, "a1")
    await finish(env, run_id, "a2", "failed", reason="x")
    assert [c for c, _ in calls] == ["retention", "catalog"]
    assert len(calls[0][1].copied_stack_ids) == 1  # a2 failed without a copy
    assert (await env.run(run_id)).hooks_done_at is not None
    await env.tick()
    assert len(calls) == 2
    # A restart before the hooks ran: they run again.
    async with env.sessions() as db:
        await db.execute(update(ScheduleRun).values(hooks_done_at=None))
        await db.commit()
    await env.svc.close()
    env.new_service()
    env.svc.after_run(second)
    await env.svc.startup()
    await idle(env.svc)
    assert [c for c, _ in calls] == ["retention", "catalog", "catalog"]


async def test_pending_ping_at_startup_sent_or_expired(env: Env) -> None:
    _, run_id, _ = await _set_urls(env, success=True, failure=True)
    await finish(env, run_id, "a1")
    await finish(env, run_id, "a2")
    async with env.sessions() as db:
        await db.execute(update(ScheduleRun).values(ping_status="pending"))
        await db.commit()
    env.pinger.calls.clear()
    await env.svc.close()
    env.advance(minutes=10)
    env.new_service()
    await env.svc.startup()
    await idle(env.svc)
    assert env.pinger.calls == [(SUCCESS_URL, True)]
    async with env.sessions() as db:
        await db.execute(update(ScheduleRun).values(ping_status="pending"))
        await db.commit()
    await env.svc.close()
    env.advance(minutes=31)
    env.new_service()
    await env.svc.startup()
    await idle(env.svc)
    assert len(env.pinger.calls) == 1
    assert (await env.run(run_id)).ping_status == "expired"


async def test_run_now_rules(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")], enabled=False)
    run_id = await env.svc.run_now(rid, "system")  # a disabled round can run by hand
    with pytest.raises(schedule_service.ScheduleError) as err:
        await env.svc.run_now(rid, "system")
    assert err.value.code == "run_in_progress"
    await env.tick()
    assert (await env.items(run_id))[0].state == "queued"
    empty = await env.round([], name="empty-example", enabled=False)
    with pytest.raises(schedule_service.ScheduleError) as err:
        await env.svc.run_now(empty, "system")
    assert err.value.code == "empty_schedule"


async def test_runs_in_progress_and_wait_idle(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    await env.svc.wait_idle(timeout=0.1)
    run_id = await start(env, rid)
    assert await env.svc.runs_in_progress() == 1
    with pytest.raises(TimeoutError):
        await env.svc.wait_idle(timeout=0.1)
    await finish(env, run_id, "a1")
    assert await env.svc.runs_in_progress() == 0
    await env.svc.wait_idle()


# --- stack deletion and purge ---------------------------------------------------------------


async def test_stack_deleted_disables_an_empty_round(env: Env) -> None:
    a = await env.node("node-a")
    one, two = await env.stack(a, "a1"), await env.stack(a, "a2")
    solo = await env.round([one], name="solo-example")
    both = await env.round([one, two], name="both-example")
    async with env.sessions() as db:
        await schedule_service.stack_deleted(db, one, env.now)
        await db.commit()
    async with env.sessions() as db:
        s1, s2 = await db.get(Schedule, solo), await db.get(Schedule, both)
        assert s1 is not None and s2 is not None
        assert (s1.enabled, s2.enabled) == (False, True)
        items = list(await db.scalars(select(ScheduleItem).where(ScheduleItem.schedule_id == both)))
        assert [(i.stack_id, i.position) for i in items] == [(two, 0)]
        entry = await db.scalar(select(AuditEntry).where(AuditEntry.action == "schedule.update"))
        assert entry is not None and entry.detail["change"] == "auto_disabled_empty"


async def test_a_whole_node_left_empty_goes_on(env: Env) -> None:
    """Stacks that come later join by themselves: the schedule stays on, and its run ends."""
    a = await env.node("node-a")
    one = await env.stack(a, "a1")
    rid = await env.round([one])
    async with env.sessions() as db:
        db.add(ScheduleScope(schedule_id=rid, node_id=a))
        await db.commit()
        await schedule_service.stack_deleted(db, one, env.now)
        await db.commit()
        schedule = await db.get(Schedule, rid)
        assert schedule is not None and schedule.enabled and schedule.next_run_at is not None
        env.now = schedule.next_run_at
    for _ in range(3):
        await env.tick()
    async with env.sessions() as db:
        (run,) = await db.scalars(select(ScheduleRun).where(ScheduleRun.schedule_id == rid))
        assert run.trigger_kind == "scheduled" and run.finished_at is not None
        assert run.status == "failed"  # nothing was copied: no success heartbeat


async def test_purge_after_180_days(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await start(env, rid)
    await finish(env, run_id, "a1")
    assert await env.svc.purge(env.now + timedelta(days=179)) == 0
    assert await env.svc.purge(env.now + timedelta(days=181)) == 1
    assert await env.items(run_id) == []
    # The operation row stays (stage 6 purges it on its own schedule).
    async with env.sessions() as db:
        assert await db.scalar(select(Node.id)) is not None


async def test_stage_6_purge_keeps_the_items(env: Env) -> None:
    """Stage 6 purges its old operations on its own schedule: the run items keep their state
    and reason, with ``operation_id`` set to null (foreign key ``SET NULL``)."""
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1"), await env.stack(a, "a2")])
    run_id = await start(env, rid)
    await finish(env, run_id, "a1")
    await finish(env, run_id, "a2", "failed", reason="restart_unhealthy")
    async with env.sessions() as db:
        await db.execute(delete(BackupCopy))
        await db.execute(delete(Operation))
        await db.commit()
    items = await env.items(run_id)
    assert [(i.state, i.reason, i.operation_id) for i in items] == [
        ("succeeded", None, None),
        ("failed", "restart_unhealthy", None),
    ]
    await env.tick(env.advance(seconds=10))  # nothing to follow, nothing changes
    assert [i.state for i in await env.items(run_id)] == ["succeeded", "failed"]
    assert (await env.run(run_id)).status == "partial"


async def test_run_that_cannot_start_is_skipped_after_ten_minutes(env: Env) -> None:
    """A run whose start keeps failing does not stay ``running`` for ever (it would hold the
    stage 9 window and "run now"): after 10 minutes it is a skipped run, alerted, with the
    failure ping, never started late."""
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")], failure_url=FAILURE_URL)
    engine = env.svc.engine

    async def broken(*args: object) -> None:
        raise RuntimeError("snapshot failed")

    real = engine._start
    engine._start = broken  # type: ignore[method-assign]
    run_id = await env.svc.run_now(rid, "system")
    await env.tick()
    assert (await env.run(run_id)).status == "running"
    assert await env.svc.busy()
    await env.tick(env.advance(minutes=9))
    assert (await env.run(run_id)).status == "running"
    await env.tick(env.advance(minutes=1))
    run = await env.run(run_id)
    assert (run.status, run.reason, run.ping_kind) == ("skipped", "start_failed", "failure")
    assert run.hooks_done_at is not None
    assert len(env.alerts.of("round_skipped")) == 1
    assert env.pinger.calls == [(FAILURE_URL, False)]
    assert env.backups.requests == []
    assert not await env.svc.busy()
    engine._start = real  # type: ignore[method-assign]
    assert await env.svc.run_now(rid, "system") != run_id


async def test_ping_urls_never_logged(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from ferryway_central.schedule.alerting import unwired_ping

    caplog.set_level(logging.DEBUG)
    marker = "success-marker-token-s8"
    _, run_id, _ = await _set_urls(env, success=True, failure=True)
    await finish(env, run_id, "a1")
    await finish(env, run_id, "a2")
    env.pinger.result = PingOutcome(True, False, 4, "timeout")
    rid2 = await env.round(
        [await env.stack(await env.node("node-y"), "y1")], name="y-example", success_url=SUCCESS_URL
    )
    run2 = await start(env, rid2)
    await finish(env, run2, "y1")
    env.rt.round_ping = unwired_ping  # type: ignore[assignment]
    rid3 = await env.round(
        [await env.stack(await env.node("node-x"), "x1")], name="x-example", success_url=SUCCESS_URL
    )
    async with env.sessions() as db:  # a URL that no longer opens (moved row, other key)
        await db.execute(
            update(Schedule).where(Schedule.id == rid3).values(ping_success_url=b"\x01" + b"0" * 40)
        )
        await db.commit()
    run3 = await start(env, rid3)
    await finish(env, run3, "x1")
    assert (await env.run(run3)).ping_error == "not_readable"
    assert marker not in caplog.text
    assert "monitor.example.test" not in caplog.text


async def test_module_hooks_run_before_service_hooks(env: Env) -> None:
    from ferryway_central.schedule import hooks

    calls: list[str] = []

    async def retention(_done: FinishedRun) -> None:
        calls.append("retention")

    async def catalog(_done: FinishedRun) -> None:
        calls.append("catalog")

    env.svc.after_run(catalog)
    hooks.after_run(retention)
    try:
        rid = await env.round([await env.stack(await env.node("node-a"), "a1")])
        run_id = await start(env, rid)
        await finish(env, run_id, "a1")
    finally:
        hooks.remove(retention)
    assert calls == ["retention", "catalog"]
    assert await env.svc.busy() is False


# --- stage 9 and stage 11 contracts ---------------------------------------------------------


async def test_service_is_the_stage_9_rounds_gate(env: Env) -> None:
    from ferryway_central.maintenance.hooks import RoundsGate

    gate: RoundsGate = env.svc  # the application sets runtime.rounds_gate to the service
    assert await gate.busy() is False
    await gate.wait_idle()


async def test_copied_stacks_include_failed_outcomes_with_a_copy(env: Env) -> None:
    """Stage 6 records a copy whenever a snapshot exists, also for a failed outcome such as a
    restart that did not come back healthy: stage 9 forgets on those stacks too."""
    from ferryway_central.schedule import hooks

    received: list[list[UUID]] = []

    async def after_round(stack_ids: Iterable[UUID]) -> None:  # stage 9 signature
        received.append(list(stack_ids))

    forget = hooks.for_stacks(after_round)
    hooks.after_run(forget)
    try:
        a, b = await env.node("node-a"), await env.node("node-b")
        stacks = [await env.stack(a, "a1"), await env.stack(b, "b1"), await env.stack(a, "a2")]
        rid = await env.round(stacks)
        run_id = await start(env, rid)
        await finish(env, run_id, "a1", "failed", reason="restart_unhealthy", copy=True)
        await finish(env, run_id, "b1", "failed", reason="x")
        await finish(env, run_id, "a2")
        assert (await env.run(run_id)).status == "partial"
        assert received == [sorted([stacks[0], stacks[2]])]
        # A run without any copy does not call stage 9.
        rid2 = await env.round([await env.stack(b, "b2")], name="second-example")
        run2 = await start(env, rid2)
        await finish(env, run2, "b2", "failed", reason="x")
        assert len(received) == 1
    finally:
        hooks.remove(forget)


async def test_deleted_round_never_pings(env: Env) -> None:
    rid, run_id, _ = await _set_urls(env, success=True, failure=True)
    # Deleted while running; the URLs are left in place here, so the close itself must not
    # set a ping for a deleted round (the API also clears them, tested there).
    async with env.sessions() as db:
        await db.execute(update(Schedule).where(Schedule.id == rid).values(deleted_at=env.now))
        await db.commit()
    await env.tick()
    run = await env.run(run_id)
    # a1 was sent and keeps going; a2 is skipped as schedule_deleted.
    assert run.status == "running"
    await finish(env, run_id, "a1")
    run = await env.run(run_id)
    assert (run.status, run.ping_status) == ("partial", "none")
    assert env.pinger.calls == []

    # Closed with a pending ping, deleted before it was sent: nothing is called.
    rid2, run2, _ = await _set_urls_named(env, "late-example")
    await finish(env, run2, "c1")
    await finish(env, run2, "c2")
    async with env.sessions() as db:
        await db.execute(
            update(ScheduleRun).where(ScheduleRun.id == run2).values(ping_status="pending")
        )
        await db.execute(update(Schedule).where(Schedule.id == rid2).values(deleted_at=env.now))
        await db.commit()
    env.pinger.calls.clear()
    await env.svc.finisher.send_ping(run2)
    assert (await env.run(run2)).ping_status == "none"
    assert env.pinger.calls == []


async def _set_urls_named(env: Env, name: str) -> tuple[UUID, UUID, list[UUID]]:
    c = await env.node("node-c")
    stacks = [await env.stack(c, "c1"), await env.stack(c, "c2")]
    rid = await env.round(stacks, name=name, success_url=SUCCESS_URL, failure_url=FAILURE_URL)
    return rid, await start(env, rid), stacks


async def test_close_lets_the_tick_end_and_stops_the_loop(env: Env) -> None:
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    loop = asyncio.ensure_future(env.svc.run())
    await env.svc._lock.acquire()  # a tick in progress
    closing = asyncio.ensure_future(env.svc.close())
    await asyncio.sleep(0.05)
    assert not closing.done()  # waits for the tick, never cancels it
    env.svc._lock.release()
    await asyncio.wait_for(closing, 5)
    await asyncio.wait_for(loop, 5)  # the loop ended by itself
    await env.svc.tick()  # nothing happens after close
    assert await env.runs(rid) == []


async def test_close_lets_a_hook_end_and_cancels_pings(env: Env) -> None:
    """A hook running at the stop (stage 9 ``forget``) may end within the close time; a ping
    is cancelled at once (the next start sends it again)."""
    gate = asyncio.Event()
    ended: list[str] = []

    async def hook() -> None:
        await gate.wait()
        ended.append("hook")

    async def ping() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            ended.append("ping cancelled")
            raise

    env.svc.spawn(hook(), hook=True)
    env.svc.spawn(ping())
    await asyncio.sleep(0)
    closing = asyncio.ensure_future(env.svc.close())
    await asyncio.sleep(0.05)
    assert ended == ["ping cancelled"]
    assert not closing.done()
    gate.set()
    await asyncio.wait_for(closing, 5)
    assert ended == ["ping cancelled", "hook"]


async def test_run_now_before_the_first_startup_is_not_interrupted(env: Env) -> None:
    """Right after the setup the loop runs the startup at its next tick; a "run now" that
    came first is this process's own run, not one left by a restart."""
    a = await env.node("node-a")
    rid = await env.round([await env.stack(a, "a1")])
    run_id = await env.svc.run_now(rid, "system")
    await env.svc.startup()
    await idle(env.svc)
    run = await env.run(run_id)
    assert (run.status, run.interrupted_at) == ("running", None)
    assert [s for _, s, _ in await states(env, run_id)] == ["queued"]


async def test_no_ping_for_a_run_closed_while_held(env: Env) -> None:
    """A run interrupted at the first start after a catalog restore closes while the rounds
    are held: no heartbeat (the old central may still be pinging the same monitor)."""
    _, run_id, _ = await _set_urls(env, success=True, failure=True)
    env.rt.recovery_hold.on = True
    await finish(env, run_id, "a1", "failed", reason="x")
    await finish(env, run_id, "a2")
    run = await env.run(run_id)
    assert (run.status, run.ping_status) == ("partial", "none")
    assert env.pinger.calls == []
