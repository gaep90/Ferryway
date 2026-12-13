"""Stage 9 maintenance wired to the stage 7 alerts: the hook adapter raises and closes
``integrity_check_failed`` (stack repositories and the catalog variant, with reason and number of
errors) and ``unknown_copy``; the channel message uses the variant title and explains the reason;
stage 6 and stage 9 raise one alert per unknown snapshot between them. SQLite and PostgreSQL."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock
from ferryway_central.backup.service import BackupService
from ferryway_central.db.models import Node, Stack, StackKind
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_maintenance import UnknownSnapshot
from ferryway_central.maintenance import unknown as unknowns
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.notify import service
from ferryway_central.notify.backup_hooks import AlertBackupHooks
from ferryway_central.notify.events import EventId
from ferryway_central.notify.maintenance_hooks import AlertMaintenanceHooks
from tests.stage6 import DEST_ID, REPO_ID, add_repository

Factory = async_sessionmaker[AsyncSession]
T0 = datetime(2026, 12, 12, 3, 0, tzinfo=UTC)
SNAP = "ab" * 32


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "_source", lambda: T0)


async def _stack(factory: Factory) -> Stack:
    async with factory() as db:
        node = Node(name="node-example")
        db.add(node)
        await db.flush()
        stack = Stack(
            node_id=node.id, key="compose:app-example", kind=StackKind.COMPOSE.value, name="app"
        )
        db.add(stack)
        await db.commit()
    await add_repository(SimpleNamespace(session_factory=factory), stack.id)  # type: ignore[arg-type]
    return stack


def _ref(stack: Stack) -> TargetRef:
    return TargetRef(
        target=f"repository:{REPO_ID}",
        destination_id=DEST_ID,
        destination_name="nas-example",
        repository_id=REPO_ID,
        stack_id=stack.id,
        stack_name=stack.name,
    )


def _catalog_ref() -> TargetRef:
    return TargetRef(
        target=f"catalog:{DEST_ID}", destination_id=DEST_ID, destination_name="nas-example"
    )


async def _alerts(factory: Factory, event: EventId, *, status: str | None = None) -> list[Alert]:
    async with factory() as db:
        stmt = select(Alert).where(Alert.event == event.value)
        if status is not None:
            stmt = stmt.where(Alert.status == status)
        return list(await db.scalars(stmt))


async def test_integrity_check_failed_and_passed(session_factory: Factory) -> None:
    hooks = AlertMaintenanceHooks()
    stack = await _stack(session_factory)
    async with session_factory.begin() as db:
        await hooks.integrity_check_failed(
            db, _ref(stack), reason="check_errors", num_errors=3, operation_id=None
        )
        await hooks.integrity_check_failed(
            db, _catalog_ref(), reason="repository_missing", num_errors=None, operation_id=None
        )
    catalog_alert, repo_alert = sorted(
        await _alerts(session_factory, EventId.INTEGRITY_CHECK_FAILED), key=lambda a: a.key
    )
    assert catalog_alert.key == f"catalog:{DEST_ID}"
    assert catalog_alert.severity == "critical" and catalog_alert.stack_id is None
    assert catalog_alert.params["variant"] == "catalog"
    assert catalog_alert.params["reason"] == "repository_missing"
    assert repo_alert.key == f"repository:{REPO_ID}"
    assert repo_alert.stack_id == stack.id and repo_alert.node_id == stack.node_id
    assert (repo_alert.params["reason"], repo_alert.params["num_errors"]) == ("check_errors", 3)

    zone = ZoneInfo("UTC")
    message = service.build_message(
        repo_alert, language="en", resolved=False, web_url=None, zone=zone
    )
    assert message.title == "Integrity check failed for app on destination nas-example"
    assert "found 3 errors" in message.text
    message = service.build_message(
        catalog_alert, language="it", resolved=False, web_url=None, zone=zone
    )
    assert "repository del catalogo" in message.title and "nas-example" in message.title
    assert "manca sulla destinazione" in message.text

    async with session_factory.begin() as db:
        await hooks.integrity_check_passed(db, _ref(stack))
        await hooks.integrity_check_passed(db, _catalog_ref())
    closed = await _alerts(session_factory, EventId.INTEGRITY_CHECK_FAILED)
    assert {a.status for a in closed} == {AlertStatus.CLOSED.value}
    assert {a.closed_by for a in closed} == {service.SYSTEM}
    resolved = service.build_message(
        next(a for a in closed if a.stack_id is None),
        language="en",
        resolved=True,
        web_url=None,
        zone=zone,
    )
    assert resolved.title == (
        "Integrity check of the catalog repository on destination nas-example passed again"
    )


async def test_a_reason_that_is_not_a_code_is_stored_as_other(session_factory: Factory) -> None:
    stack = await _stack(session_factory)
    async with session_factory.begin() as db:
        await AlertMaintenanceHooks().integrity_check_failed(
            db, _ref(stack), reason="restic said: Fatal", num_errors=None, operation_id=None
        )
    (alert,) = await _alerts(session_factory, EventId.INTEGRITY_CHECK_FAILED)
    assert alert.params["reason"] == "other"


async def test_a_failed_alert_write_keeps_the_transaction(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ferryway_central import alerts

    async def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(alerts, "integrity_check_failed", broken)
    stack = await _stack(session_factory)
    async with session_factory.begin() as db:
        db.add(Node(name="node-kept-example"))
        await db.flush()
        await AlertMaintenanceHooks().integrity_check_failed(
            db, _ref(stack), reason="check_errors", num_errors=1, operation_id=None
        )
    async with session_factory() as db:
        assert await db.scalar(select(Node).where(Node.name == "node-kept-example")) is not None


async def _stage6_finds(factory: Factory, snapshot: str) -> None:
    """Stage 6's orphan scan meets ``snapshot`` (its real "unknown copy" path)."""
    runtime = SimpleNamespace(session_factory=factory, backup_alerts=AlertBackupHooks(factory))
    await BackupService._alert_unknown_copy(
        SimpleNamespace(runtime=runtime),  # type: ignore[arg-type]
        REPO_ID,
        {"id": snapshot, "hostname": "node-example", "tags": ["x"]},
        "",
    )


async def _stage9_finds(factory: Factory, stack: Stack, snapshot: str) -> None:
    """Stage 9's reconcile meets ``snapshot`` (as ``forget.reconcile`` records it)."""
    hooks = AlertMaintenanceHooks()
    async with factory.begin() as db:
        row, new = await unknowns.record(db, REPO_ID, {"id": snapshot}, T0)
        if new:
            await hooks.unknown_copy(db, _ref(stack), row.snapshot_id)


@pytest.mark.parametrize("stage9_first", [False, True])
async def test_one_unknown_copy_alert_between_stage6_and_stage9(
    session_factory: Factory, stage9_first: bool
) -> None:
    stack = await _stack(session_factory)
    if stage9_first:
        await _stage9_finds(session_factory, stack, SNAP)
        await _stage6_finds(session_factory, SNAP)
    else:
        await _stage6_finds(session_factory, SNAP)
        await _stage9_finds(session_factory, stack, SNAP)
    await _stage9_finds(session_factory, stack, SNAP)
    await _stage6_finds(session_factory, SNAP)
    (alert,) = await _alerts(session_factory, EventId.UNKNOWN_COPY)
    assert alert.status == AlertStatus.OPEN.value
    assert alert.key == f"repository:{REPO_ID}:snapshot:{SNAP}"
    assert alert.occurrences == 1 and alert.severity == "high" and alert.stack_id == stack.id

    # Acknowledged on the repository page (stage 9 API): the alert closes, and neither stage
    # raises it again.
    async with session_factory.begin() as db:
        row = await db.scalar(select(UnknownSnapshot))
        assert row is not None
        row.acknowledged_at = T0
        await AlertMaintenanceHooks().unknown_copy_closed(db, REPO_ID, row.snapshot_id)
    await _stage6_finds(session_factory, SNAP)
    await _stage9_finds(session_factory, stack, SNAP)
    (alert,) = await _alerts(session_factory, EventId.UNKNOWN_COPY)
    assert alert.status == AlertStatus.CLOSED.value and alert.closed_by == service.SYSTEM


async def test_an_odd_snapshot_id_has_one_key(session_factory: Factory) -> None:
    """A snapshot id that is not a restic id (a forged one) is stored cut to 64 characters:
    both stages derive the alert key from the stored id, so raise and close meet."""
    stack = await _stack(session_factory)
    odd = "Z" * 80
    await _stage6_finds(session_factory, odd)
    await _stage9_finds(session_factory, stack, odd)
    (alert,) = await _alerts(session_factory, EventId.UNKNOWN_COPY, status="open")
    async with session_factory.begin() as db:
        await AlertMaintenanceHooks().unknown_copy_closed(db, REPO_ID, odd[:64])
    assert await _alerts(session_factory, EventId.UNKNOWN_COPY, status="open") == []
    assert alert.params["snapshot"].startswith("invalid-")
