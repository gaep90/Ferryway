"""What a migration leaves behind: snapshots without a catalog row (the central stopped between
the snapshot and the row) are adopted as that migration's and never count for retention, and the
operations of migrations closed for 180 days are purged while open ones keep everything. Every
value is invented."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.backup.service import ORPHAN_ADOPTED, ORPHAN_HOT, BackupService
from ferryway_central.clock import utcnow
from ferryway_central.db.models import AuditEntry, Component, Operation
from ferryway_central.db.models_maintenance import UnknownSnapshot
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy, OperationLog, OperationStep
from ferryway_central.migration import copies as mc
from ferryway_central.migration.service import MigrationService
from tests.maintenance_fixtures import FakeAccess, World, add_copy, hexid, make_world
from tests.stage6 import RecordingAlerts
from tests.test_maintenance_forget import T0, copies, daily_copies, run_forget

HOT, FINAL, LOST, IMAGE_1, IMAGE_2, STRAY = (hexid(n, "a") for n in range(1, 7))
IMAGE = "registry.example.test/team/web:2.1"


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> World:
    return await make_world(session_factory, FakeAccess(tmp_path))


async def migration(world: World, state: str, **kw: Any) -> UUID:
    async with world.sessions() as db:
        mig = StackMigration(
            state=state,
            stack_id=world.stack_id,
            origin_node_id=world.node_id,
            target_node_id=world.node_id,
            created_by="system",
            **kw,
        )
        db.add(mig)
        await db.commit()
        return mig.id


async def operation(world: World, mid: UUID | None, type_: str, **kw: Any) -> UUID:
    values: dict[str, Any] = {
        "status": "succeeded",
        "params": {"repository_id": str(world.repository_id)},
        "created_at": T0,
        "sent_at": T0,
        "finished_at": T0 + timedelta(minutes=10),
        **kw,
    }
    async with world.sessions() as db:
        op = Operation(
            type=type_,
            node_id=world.node_id,
            stack_id=world.stack_id,
            requested_by="system",
            deadline_at=T0,
            migration_id=mid,
            **values,
        )
        db.add(op)
        await db.commit()
        return op.id


def listed(world: World, op_id: UUID, snapshot: str, kind: str = "data", **kw: Any) -> Any:
    return {
        "id": snapshot,
        "time": (T0 + timedelta(minutes=5)).isoformat(),
        "hostname": str(world.node_id),
        "tags": [f"fw-stack={world.stack_id}", f"fw-op={op_id}", f"fw-kind={kind}"],
        "summary": {"total_bytes_processed": 300, "total_files_processed": 4},
        **kw,
    }


def copy_result(snapshot: str, **kw: Any) -> dict[str, Any]:
    return {
        "failure": "none",
        "from_agent": True,
        "copy": {
            "snapshot_id": snapshot,
            "complete": True,
            "summary": {"total_bytes_processed": 200, "total_files_processed": 3},
            **kw,
        },
    }


def params(world: World, mode: str) -> dict[str, Any]:
    return {"repository_id": str(world.repository_id), "mode": mode}


async def _stage(world: World, mid: UUID) -> list[dict[str, Any]]:
    """A hot copy, a final copy, a final copy that failed without a result, and an export of
    two images whose result names the first only."""
    hot = await operation(
        world, mid, "migration.copy", params=params(world, "hot"), result=copy_result(HOT)
    )
    final = await operation(
        world, mid, "migration.copy", params=params(world, "final"), result=copy_result(FINAL)
    )
    lost = await operation(
        world,
        mid,
        "migration.copy",
        params=params(world, "final"),
        status="failed",
        result={"outcome": "failed", "failure": "closed_by_admin"},
    )
    images = await operation(
        world,
        mid,
        "image.export",
        params={**params(world, "hot"), "references": [IMAGE]},
        result={
            "images": [
                {
                    "reference": IMAGE,
                    "image_id": "sha256:" + "5" * 64,
                    "snapshot_id": IMAGE_1,
                    "sha256": "6" * 64,
                    "tar_bytes": 900,
                    "failure": "none",
                }
            ]
        },
    )
    return [
        listed(world, hot, HOT),
        listed(world, final, FINAL),
        listed(world, lost, LOST),
        listed(world, images, IMAGE_1, "image"),
        listed(world, images, IMAGE_2, "image"),
    ]


def _scan(world: World, snapshots: list[dict[str, Any]]) -> tuple[BackupService, RecordingAlerts]:
    async def every(tags: Any) -> list[dict[str, Any]]:
        return snapshots if not tags else []

    runtime: Any = world.runtime
    runtime.backup_alerts = RecordingAlerts()
    runtime.backup_storage = SimpleNamespace(restic=lambda _id: SimpleNamespace(snapshots=every))
    runtime.backups = BackupService(runtime)
    return runtime.backups, runtime.backup_alerts


async def test_snapshots_of_a_migration_without_a_row_are_adopted(world: World) -> None:
    mid = await migration(world, "precopied")
    backups, alerts = _scan(world, await _stage(world, mid))
    # No copy nor backup of the stack is recent: the scan finds the repository by itself.
    assert await backups.scan_orphans(T0 + timedelta(hours=1)) == 5
    assert await backups.scan_orphans(T0 + timedelta(hours=1)) == 0
    await backups.close()
    assert alerts.kinds() == []
    found = {c.data_snapshot_id: c for c in (await copies(world)).values()}
    assert {c.migration_id for c in found.values()} == {mid}
    assert {s: (c.kind, c.hot, c.complete) for s, c in found.items()} == {
        HOT: ("migration", True, True),
        FINAL: ("migration", False, True),
        LOST: ("migration", True, False),  # nobody knows whether the stack ran meanwhile
        IMAGE_1: ("image", False, True),
        IMAGE_2: ("image", False, True),
    }
    assert found[HOT].size_bytes == 200 and found[LOST].size_bytes == 300
    assert found[HOT].status == "meta_pending" and found[IMAGE_1].status == "ok"
    assert [r["reference"] for r in found[IMAGE_1].image_refs or []] == [IMAGE]
    assert found[IMAGE_2].image_refs == []


async def test_the_two_kinds_of_hot_snapshot_are_told_apart(world: World) -> None:
    """The pre-copy of a stack with a database is a backup, which reads the data once with the
    stack running (``fw-kind=hot``): no copy, removed by the next cleanup. The hot copy of a
    migration (``fw-copy=precopy``) is one, kept while the migration is open."""
    mid = await migration(world, "precopied")
    backup = await operation(world, mid, "backup", repository_id=world.repository_id)
    precopy = await operation(world, mid, "migration.copy", params=params(world, "hot"))
    first_pass = listed(world, backup, LOST, "hot")
    hot = listed(world, precopy, HOT)
    hot["tags"] += ["fw-copy=precopy", f"fw-migration={mid}"]
    backups, _alerts = _scan(world, [])
    assert await backups.adopt_orphan(world.repository_id, first_pass, T0) == ORPHAN_HOT
    assert await backups.adopt_orphan(world.repository_id, hot, T0) == ORPHAN_ADOPTED
    await backups.close()
    [copy] = (await copies(world)).values()
    assert (copy.data_snapshot_id, copy.hot, copy.migration_id) == (HOT, True, mid)


async def _backup(world: World, age: timedelta, seed: int, **result: Any) -> BackupCopy:
    copy_id, op_id = await add_copy(world, utcnow() - age, data_id=hexid(seed, "b"))
    async with world.sessions() as db:
        op = await db.get(Operation, op_id)
        copy = await db.get(BackupCopy, copy_id)
        assert op is not None and copy is not None
        op.result = {"outcome": "succeeded", "hot": None, "full_check": None, **result}
        await db.commit()
        return copy


async def _hot(world: World, mid: UUID, age: timedelta, parent: str, found: str) -> BackupCopy:
    op_id = await operation(
        world,
        mid,
        "migration.copy",
        params={**params(world, "hot"), "parent_snapshot_id": parent},
        result=copy_result(HOT, full_check_reason=found),
    )
    async with world.sessions() as db:
        op = await db.get(Operation, op_id)
        assert op is not None
        copy = mc.data_copy(op, world.repository_id, HOT, utcnow() - age)
        db.add(copy)
        await db.commit()
        return copy


HOUR, OLD = timedelta(hours=1), timedelta(hours=25)
READ = {"hot": {"total_bytes_processed": 1}}


@pytest.mark.parametrize(
    ("last", "hot", "reason"),
    [
        # The hot copy compared its files with the last copy, not long ago.
        ((3 * OLD, {}), (HOUR, True, ""), None),
        ((3 * OLD, {}), (OLD, True, ""), "not_compared"),
        # What it found stays true however old it is.
        ((3 * OLD, {}), (OLD, True, "hidden_change"), "hidden_change"),
        ((3 * OLD, {}), (HOUR, True, "check_failed"), "check_failed"),
        # A newer copy than the one it compared with: only what that backup checked counts.
        ((HOUR, READ), (HOUR, False, ""), None),
        ((HOUR, {}), (HOUR, False, ""), "not_compared"),
        # No hot copy: a database stack, a recent backup, the way back.
        ((HOUR, READ), None, None),
        ((HOUR, {"full_check": "first_copy"}), None, None),
        ((HOUR, {}), None, "not_compared"),
        ((OLD, READ), None, "not_compared"),
        (None, None, "first_copy"),
    ],
)
async def test_when_the_final_copy_may_start_from_the_last_one(
    world: World,
    last: tuple[timedelta, dict[str, Any]] | None,
    hot: tuple[timedelta, bool, str] | None,
    reason: str | None,
) -> None:
    mid = await migration(world, "precopied")
    copy = await _backup(world, last[0], 1, **last[1]) if last else None
    pre = None
    if hot is not None and copy is not None:
        age, same, found = hot
        pre = await _hot(world, mid, age, copy.data_snapshot_id if same else HOT, found)
    async with world.sessions() as db:
        assert await mc.final_full_check(db, copy, pre, option=False) == reason
        assert await mc.final_full_check(db, copy, pre, option=True) == "option"


async def test_snapshots_of_a_running_migration_step_wait_for_its_result(world: World) -> None:
    """An export writes one snapshot per image long before its result: no alert meanwhile."""
    mid = await migration(world, "precopying")
    copy = await operation(world, mid, "migration.copy", status="running", finished_at=None)
    export = await operation(world, mid, "image.export", status="unknown", finished_at=None)
    snapshots = [listed(world, copy, HOT), listed(world, export, IMAGE_1, "image")]
    backups, alerts = _scan(world, snapshots)
    assert await backups.scan_orphans(T0 + timedelta(hours=1)) == 0
    await backups.close()
    assert alerts.kinds() == [] and await copies(world) == {}


async def test_a_snapshot_that_only_looks_like_a_migration_s_is_unknown(world: World) -> None:
    mid = await migration(world, "precopied")
    copy = await operation(world, mid, "migration.copy", params=params(world, "hot"))
    _, backup = await add_copy(world, T0, data_id=hexid(1, "d"))
    elsewhere = await operation(
        world, mid, "migration.copy", params={"repository_id": str(uuid4()), "mode": "hot"}
    )
    snapshots = [
        listed(world, copy, HOT, "image"),  # a copy writes no image
        listed(world, copy, FINAL, hostname=str(uuid4())),
        listed(world, backup, IMAGE_1, "image"),
        listed(world, elsewhere, LOST),
        listed(world, uuid4(), STRAY),
    ]
    backups, alerts = _scan(world, snapshots)
    assert await backups.scan_orphans(T0 + timedelta(hours=1)) == 0
    await backups.close()
    assert alerts.kinds() == ["unknown_copy"] * 5


@pytest.mark.parametrize("state", ["rolled_back", "cancelled"])
async def test_adopted_snapshots_never_count_for_retention(world: World, state: str) -> None:
    """Kept while the migration is open, all gone once it is final; the regular copies keep
    their own plan either way."""
    regular = await daily_copies(world, 2)
    async with world.sessions() as db:
        db.add(Component(stack_id=world.stack_id, kind="image", key=IMAGE))
        await db.commit()
    mid = await migration(world, state)
    access: Any = world.runtime.maintenance_access
    stored = access.state(world.repository_id)
    stored["snapshots"].extend(await _stage(world, mid))
    access.write(world.repository_id, stored)
    world.runtime.backups = BackupService(world.runtime)  # type: ignore[arg-type]
    now = T0 + timedelta(days=2)
    assert (await run_forget(world, now)).detail["unknown"] == 0
    await world.runtime.backups.close()
    async with world.sessions() as db:
        for copy in await db.scalars(select(BackupCopy).where(BackupCopy.migration_id == mid)):
            copy.status, copy.meta_snapshot_id = "ok", None  # its metadata was written
        await db.commit()
    world.runtime.backups = None
    assert (await run_forget(world, now)).outcome == "done"
    after = {c.data_snapshot_id: c.status for c in (await copies(world)).values()}
    assert [after[hexid(n, "d")] for n in (1, 2)] == ["ok", "ok"] and len(regular) == 2
    kept = {s for s in (HOT, FINAL, LOST, IMAGE_1, IMAGE_2) if after[s] == "ok"}
    # The image the stack still uses follows its own rule (the newest copy of it stays).
    assert kept == ({IMAGE_1} if state == "cancelled" else {HOT, FINAL, LOST, IMAGE_1, IMAGE_2})
    async with world.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(UnknownSnapshot)) == 0


# --- purge ----------------------------------------------------------------------------------


async def _history(world: World, mid: UUID, *, at: Any) -> list[UUID]:
    """A stretch with its step, a child with a log line, a check, and a backup of the stretch."""
    when = {"created_at": at, "sent_at": at, "finished_at": at + timedelta(minutes=5)}
    parent = await operation(world, mid, "migration.precopy", **when)
    child = await operation(world, mid, "restore.data", parent_id=parent, **when)
    check = await operation(world, mid, "migration.check", **when)
    backup = await operation(world, mid, "backup", parent_id=parent, **when)
    async with world.sessions() as db:
        db.add(OperationStep(operation_id=parent, name="data", position=1, state="done"))
        db.add(OperationLog(operation_id=child, seq=1, at=at, level="info", text="line"))
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        mig.result = {"stretch": str(parent)}
        await db.commit()
    return [parent, child, check, backup]


async def _ids(world: World, model: Any) -> set[Any]:
    async with world.sessions() as db:
        return set(await db.scalars(select(model)))


async def test_operations_of_closed_migrations_are_purged_after_180_days(world: World) -> None:
    now = T0 + timedelta(days=400)
    old, recent = T0, now - timedelta(days=10)
    closed = await migration(world, "closed", closed_at=old, updated_at=old)
    gone = await _history(world, closed, at=old)
    copy_id, copy_op = await add_copy(world, old, data_id=hexid(1, "d"), kind="migration")
    async with world.sessions() as db:
        op = await db.get(Operation, copy_op)
        assert op is not None
        op.migration_id = closed
        await db.commit()
    # Kept: an open migration whose clean-up waits for the old node, however old; one closed
    # lately; one with an operation whose outcome nobody closed yet; another feature's backup.
    waiting = await _history(world, await migration(world, "cleaning", updated_at=old), at=old)
    late = await _history(
        world, await migration(world, "cancelled", closed_at=recent, updated_at=recent), at=old
    )
    doubtful_id = await migration(world, "failed", closed_at=old, updated_at=old)
    doubtful = await _history(world, doubtful_id, at=old)
    doubtful.append(
        await operation(world, doubtful_id, "stack.remove", status="unknown", finished_at=None)
    )
    _, regular = await add_copy(world, now - timedelta(days=1), data_id=hexid(2, "d"))

    service = MigrationService(world.runtime)  # type: ignore[arg-type]
    backups = BackupService(world.runtime)  # type: ignore[arg-type]
    assert await backups.purge(now) == 0, "a migration's backups go with the migration"
    assert await service.purge(now) == len(gone) + 1
    assert await service.purge(now) == 0
    left = {o.id for o in await _ids(world, Operation)}
    assert left == {*waiting, *late, *doubtful, regular}
    assert len(await _ids(world, OperationStep)) == 3 == len(await _ids(world, OperationLog))
    # The history of the stack stays: the migration and its copy.
    rows = {m.id: m.state for m in await _ids(world, StackMigration)}
    assert rows[closed] == "closed" and len(rows) == 4
    assert (await copies(world))[copy_id].operation_id is None
    entries = [e for e in await _ids(world, AuditEntry) if e.action.endswith("purge_migrations")]
    assert [e.detail for e in entries] == [{"migrations": 1, "operations": 5}]


async def test_a_purge_with_nothing_to_do_takes_no_write_lock(world: World) -> None:
    await _history(world, await migration(world, "cleaning"), at=T0)
    service = MigrationService(world.runtime)  # type: ignore[arg-type]
    if world.runtime.session_factory.kw["bind"].dialect.name != "sqlite":
        pytest.skip("SQLite's write lock")
    async with world.sessions() as db:
        await db.connection()  # BEGIN IMMEDIATE: holds the write lock
        assert await service.purge(T0 + timedelta(days=400)) == 0
        await db.rollback()


@pytest.mark.parametrize("type_", ["stack.remove", "image.import", "restore.data"])
async def test_the_sweep_sees_every_unknown_child_of_a_migration(world: World, type_: str) -> None:
    """The sweep reads first whether any child is unknown: the migration's own types count for
    the migration service, a restore's child does not."""
    world.runtime.channels = SimpleNamespace(get=lambda _node_id: None)
    service = MigrationService(world.runtime)  # type: ignore[arg-type]
    unknown: dict[str, Any] = {"status": "unknown", "finished_at": None, "unknown_since": T0}
    await operation(world, None, "restore.data", **unknown)
    now = T0 + timedelta(hours=2)
    assert await service.sweep_children(now) == []
    child = await operation(world, await migration(world, "cleaning"), type_, **unknown)
    assert [op.id for op, _since in await service.sweep_children(now)] == [child]
    assert await service.sweep_children(now) == []
