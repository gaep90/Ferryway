"""Phase 2 retention with real restic 0.20.0 (``./dev py-test-restic``): a hot pre-copy and the
copies of an open migration stay; once the migration is final the hot copy goes at the next
forget step; image copies keep only the newest copy of an image the stack still uses."""

import os
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.db.models import Component
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy
from tests.maintenance_fixtures import RESTIC, World, add_copy
from tests.test_maintenance_restic import (
    T0,
    backup,
    keep_last,
    listed,
    repo_path,
    run,
    world,  # noqa: F401 - the fixture
)

pytestmark = pytest.mark.skipif(not RESTIC, reason="restic not available (./dev py-test-restic)")


async def _snapshot_copy(
    w: World,
    day: int,
    *,
    kind: str = "scheduled",
    hot: bool = False,
    mig: UUID | None = None,
    image: str | None = None,
) -> UUID:
    at = T0 + timedelta(days=day)
    copy_id, op_id = await add_copy(w, at, data_id="0" * 64, kind=kind)
    tags = [f"fw-stack={w.stack_id}", f"fw-op={op_id}"]
    host = str(w.node_id)
    data = backup(
        repo_path(w),
        at,
        os.urandom(500),
        [*tags, "fw-kind=image" if image else "fw-kind=data"],
        host,
    )
    meta = (
        None if image else backup(repo_path(w), at, os.urandom(64), [*tags, "fw-kind=meta"], host)
    )
    async with w.sessions() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        copy.data_snapshot_id, copy.meta_snapshot_id = data, meta
        copy.hot, copy.migration_id = hot, mig
        if image:
            copy.image_refs = [{"reference": image, "image_id": "sha256:" + "1" * 64}]
        await db.commit()
    return copy_id


async def test_hot_and_image_copies_follow_the_migration(world: World) -> None:  # noqa: F811
    w = world
    async with w.sessions() as db:
        mig = StackMigration(
            state="precopied",
            stack_id=w.stack_id,
            origin_node_id=w.node_id,
            target_node_id=w.node_id,
            created_by="system",
            items=[],
            choices={},
            generation=1,
        )
        db.add(mig)
        db.add(Component(stack_id=w.stack_id, kind="image", key="local/app:dev"))
        await db.commit()
        mid = mig.id
    regular = [await _snapshot_copy(w, d) for d in range(2)]
    hot = await _snapshot_copy(w, 3, kind="migration", hot=True, mig=mid)
    old_image = await _snapshot_copy(w, 4, kind="image", image="local/app:dev")
    new_image = await _snapshot_copy(w, 5, kind="image", image="local/app:dev")
    unused_image = await _snapshot_copy(w, 6, kind="image", image="gone/thing:1")
    await keep_last(w, 1)
    result = await run(w, "forget")
    assert result.outcome == "done", result
    async with w.sessions() as db:
        rows = {c.id: c for c in await db.scalars(select(BackupCopy))}
    assert rows[hot].status == "ok", "a hot copy stays while its migration is open"
    assert rows[regular[-1]].status == "ok" and rows[regular[0]].status == "forgotten"
    assert rows[new_image].status == "ok"
    assert rows[old_image].status == "forgotten" and rows[unused_image].status == "forgotten"
    assert rows[hot].data_snapshot_id in listed(w)
    assert rows[old_image].data_snapshot_id not in listed(w)
    # The migration ends: the hot copy goes at the next forget step (owner question 9).
    async with w.sessions() as db:
        row = await db.get(StackMigration, mid)
        assert row is not None
        row.state = "cancelled"
        await db.commit()
    result = await run(w, "forget")
    assert result.outcome == "done", result
    async with w.sessions() as db:
        gone = await db.get(BackupCopy, hot)
        assert gone is not None and gone.status == "forgotten"
        assert (await db.get(BackupCopy, new_image)).status == "ok"  # type: ignore[union-attr]
    assert gone.data_snapshot_id not in listed(w)
