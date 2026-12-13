"""Stage 8 rounds wired to the stage 7 alerts: the hook adapter raises and closes the stage 7
events, a failed alert write never costs the round its state, every alerted skip has a text,
and ping URLs follow stage 7's rule. SQLite and PostgreSQL."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import alerts, clock
from ferryway_central.db.models import Node, Stack, StackKind
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.notify import catalog, ping
from ferryway_central.notify.events import EventId
from ferryway_central.notify.schedule_hooks import AlertScheduleHooks
from ferryway_central.schedule import model as sm
from ferryway_central.schedule.alerting import RoundStack

Factory = async_sessionmaker[AsyncSession]
T0 = datetime(2026, 12, 10, 2, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "_source", lambda: T0)


async def _stack(factory: Factory) -> tuple[Node, Stack]:
    async with factory() as db:
        node = Node(name="node-example")
        db.add(node)
        await db.flush()
        stack = Stack(
            node_id=node.id, key="compose:app-example", kind=StackKind.COMPOSE.value, name="app"
        )
        db.add(stack)
        await db.commit()
        return node, stack


async def _open(factory: Factory, event: EventId) -> list[Alert]:
    async with factory() as db:
        rows = await db.scalars(
            select(Alert).where(Alert.event == event.value, Alert.status == AlertStatus.OPEN.value)
        )
        return list(rows)


async def test_hooks_raise_and_close_the_stage7_events(session_factory: Factory) -> None:
    hooks = AlertScheduleHooks()
    node, stack = await _stack(session_factory)
    async with session_factory.begin() as db:
        await hooks.round_skipped(db, "nightly-example", T0)
        await hooks.stacks_skipped_node_unreachable(db, node, ["app"])
        await hooks.backup_skipped(db, stack, node.name, "skipped_stack_busy")
    (skipped,) = await _open(session_factory, EventId.ROUND_SKIPPED)
    assert skipped.params["rounds"] == ["nightly-example (2026-12-10T02:30:00+00:00)"]
    (unreachable,) = await _open(session_factory, EventId.STACK_SKIPPED_NODE_UNREACHABLE)
    assert unreachable.node_id == node.id
    (failed,) = await _open(session_factory, EventId.BACKUP_FAILED)
    assert failed.stack_id == stack.id
    assert failed.params["reason"] == "skipped_stack_busy"
    assert failed.params["operation_id"] is None

    async with session_factory.begin() as db:
        await hooks.rounds_on_time(db)
        await hooks.node_back_for_rounds(db, node.id)
    assert await _open(session_factory, EventId.ROUND_SKIPPED) == []
    assert await _open(session_factory, EventId.STACK_SKIPPED_NODE_UNREACHABLE) == []


async def test_summary_maps_the_outcome_of_each_stack(session_factory: Factory) -> None:
    async with session_factory.begin() as db:
        await AlertScheduleHooks().round_summary(
            db,
            "nightly-example",
            succeeded=1,
            failed=1,
            skipped=1,
            duration_s=90,
            stacks=[
                RoundStack(name="app-example", outcome="succeeded", duration_s=40, downtime_s=5),
                RoundStack(name="db-example", outcome="incomplete", duration_s=30, downtime_s=30),
                RoundStack(name="web-example", outcome="cancelled", duration_s=0, downtime_s=0),
            ],
        )
    async with session_factory() as db:
        summary = await db.scalar(select(Alert).where(Alert.event == EventId.ROUND_SUMMARY.value))
    assert summary is not None
    assert summary.params["stacks_succeeded"] == ["app-example (40 s / 5 s)"]
    # An incomplete copy makes the round not succeeded (owner decision of 11 Dec).
    assert summary.params["stacks_failed"] == ["db-example (30 s / 30 s)"]
    assert summary.params["stacks_skipped"] == ["web-example (0 s / 0 s)"]


async def test_a_failed_alert_keeps_the_round_state(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("alert store down")

    monkeypatch.setattr(alerts, "round_skipped", broken)
    async with session_factory() as db:
        db.add(Node(name="node-kept-example"))
        await db.flush()
        await AlertScheduleHooks().round_skipped(db, "nightly-example", T0)
        await db.commit()
    async with session_factory() as db:
        assert await db.scalar(select(Node).where(Node.name == "node-kept-example")) is not None
    assert "could not record the round_skipped alert (RuntimeError)" in caplog.text
    assert "alert store down" not in caplog.text


@pytest.mark.parametrize("language", ["en", "it"])
def test_every_alerted_skip_has_a_text(language: str) -> None:
    for code in sm.ALERTED_SKIPS:
        reason = f"skipped_{code}"
        assert catalog.reason(language, "backup", reason) != catalog.text(
            language, "reasonCode", {"code": reason}
        ), reason


@pytest.mark.parametrize(
    "url",
    [
        "https://monitor.example.test/api/push/token#part",
        "ftp://monitor.example.test/x",
        "https:///no-host",
        "https://monitor.example.test/a\x01b",
        "https://monitor.example.test/" + "a" * 2048,
    ],
)
def test_ping_urls_follow_the_stage7_rule(url: str) -> None:
    with pytest.raises(ping.PingUrlError) as err:
        sm.validate_ping_url(url)
    assert "monitor" not in str(err.value)
    # Whatever stage 7's sender refuses, the rounds refuse too.
    ok = "https://monitor.example.test/api/push/token?status=up"
    assert sm.validate_ping_url(ok) == ping.validate_ping_url(ok) == ok
