"""A migration put in the database in a given state, for the tests that start after the switch:
the whole way through the checks, the pre-copy and the switch takes most of a flow test's time.
Every value is invented."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select, update

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Node, Operation, OperationStatus, Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import (
    BackupCopy,
    CopyKind,
    CopyStatus,
    LockMode,
    LockResource,
    OperationStep,
)
from ferryway_central.db.models_restore import ClaimKind, StackKeyClaim
from tests.migration_fixtures import snap
from tests.stage6 import call, runtime_of

KEY = "compose:example"
VOLUME = "example_pgdata"
BIND = "/srv/example/config"
DATA = "/srv/example/app/data"
"""The bind folder the default inventory really shows: a running switch asks about it."""
ITEMS = [
    {"kind": "volume", "source": VOLUME, "target": VOLUME, "size": 2000},
    {"kind": "bind", "source": BIND, "target": BIND, "size": 1000},
]
STOPPED = ["example-app-1", "example-db-1"]
POLICIES = [
    {"container": "example-app-1", "name": "unless-stopped", "max_retries": 0},
    {"container": "example-db-1", "name": "always", "max_retries": 0},
]
FINAL_SNAPSHOT = snap("final copy of the switch")


def seed(env: Any, n: Any, state: str = "pending_confirmation", **values: Any) -> str:
    """The migration of ``example`` from ``n.na`` to ``n.nb`` in ``state``: with
    ``pending_confirmation`` the stack is on the new node, otherwise on the old one, stopped
    there by the switch's stop in both cases. Returns its id."""
    runtime = runtime_of(env.client)
    origin, target = UUID(n.na.node_id), UUID(n.nb.node_id)
    from tests.test_migration_flow import stopped_inventory

    n.a.inventory = stopped_inventory("inv-a-seeded")
    if state == "pending_confirmation":
        from tests import inventory_fixtures as fx

        n.b.inventory = fx.default_inventory(inventory_id="inv-b-seeded")

    async def go() -> str:
        now = utcnow()
        async with runtime.session_factory() as db:
            stack = await db.scalar(select(Stack).where(Stack.key == KEY))
            assert stack is not None
            mig = StackMigration(
                state=state,
                stack_id=stack.id,
                origin_node_id=origin,
                target_node_id=target,
                created_by="test",
                created_at=now - timedelta(hours=1),
                updated_at=now,
                items=ITEMS,
                choices={"accepted": [], "macvlan_parents": {}},
                recreate_route="agent_compose",
                expected_key=KEY,
                recreated_key=KEY,
                preflight={},
                stopped_containers=STOPPED,
                previous_policies=POLICIES,
                origin_was_running=True,
                origin_action="stopped",
                first_stop_at=now - timedelta(minutes=10),
                arrival_objects=[],
                result={},
            )
            db.add(mig)
            await db.flush()
            stop = Operation(
                type="stack.stop",
                node_id=origin,
                stack_id=stack.id,
                status=OperationStatus.SUCCEEDED.value,
                requested_by="system",
                params={},
                deadline_at=now,
                created_at=now - timedelta(minutes=10),
                finished_at=now - timedelta(minutes=9),
                migration_id=mig.id,
            )
            db.add(stop)
            await db.flush()
            mig.stop_operation_id = stop.id
            source = await db.scalar(select(BackupCopy).where(BackupCopy.stack_id == stack.id))
            assert source is not None
            copy = BackupCopy(
                stack_id=stack.id,
                repository_id=source.repository_id,
                node_id=origin,
                kind=CopyKind.MIGRATION.value,
                data_snapshot_id=FINAL_SNAPSHOT,
                snapshot_time=now - timedelta(minutes=8),
                status=CopyStatus.OK.value,
                complete=True,
                hot=False,
                created_at=now - timedelta(minutes=8),
                migration_id=mig.id,
            )
            db.add(copy)
            await db.flush()
            mig.final_copy_id = copy.id
            if state == "pending_confirmation":
                mig.switched_at = now - timedelta(minutes=5)
                stack.node_id = target
                db.add(
                    StackKeyClaim(
                        node_id=origin,
                        key=KEY,
                        stack_id=stack.id,
                        kind=ClaimKind.REMNANT.value,
                        migration_id=mig.id,
                        created_at=now,
                    )
                )
            else:
                db.add(
                    StackKeyClaim(
                        node_id=target,
                        key=KEY,
                        stack_id=stack.id,
                        kind=ClaimKind.RESERVED.value,
                        migration_id=mig.id,
                        created_at=now,
                    )
                )
            for name, value in values.items():
                setattr(mig, name, value)
            mid = str(mig.id)
            await db.commit()
            return mid

    result: str = call(env.client, go)
    return result


def seed_running(
    env: Any, n: Any, step: str, *, bag: dict[str, Any] | None = None, **values: Any
) -> str:
    """A switch that runs, at ``step``: its parent operation, steps and locks. Nothing moves
    until :func:`go_on`. From ``recreate`` on the final copy has its metadata; at
    ``definition`` and ``stop`` the old stack runs. Returns the migration's id."""
    before_stop = step in ("definition", "updates", "stop")
    mid = seed(
        env,
        n,
        "switching",
        **{
            "step": step,
            "items": [
                {"kind": "bind", "source": DATA, "target": DATA, "size": 1000},
                {"kind": "volume", "source": VOLUME, "target": VOLUME, "size": 2000},
            ],
            "preflight": {"facts": {"source": {}, "arrival": {}}, "checks": []},
            **(
                {"stop_operation_id": None, "stopped_containers": None, "previous_policies": None}
                | {"origin_was_running": None, "origin_action": None, "first_stop_at": None}
                | {"final_copy_id": None}
                if before_stop
                else {}
            ),
            **values,
        },
    )
    if before_stop:
        from tests import inventory_fixtures as fx

        n.a.inventory = fx.default_inventory(inventory_id="inv-a-running")
    runtime = runtime_of(env.client)

    async def go() -> None:
        from ferryway_central.backup import locks
        from ferryway_central.definitions import bundle as bundles
        from ferryway_central.migration import model as m

        now = utcnow()
        async with runtime.session_factory() as db:
            mig = await db.get(StackMigration, UUID(mid))
            assert mig is not None
            parent = Operation(
                type=m.TYPE_SWITCH,
                node_id=mig.target_node_id,
                stack_id=mig.stack_id,
                status=OperationStatus.RUNNING.value,
                requested_by="test",
                params={},
                deadline_at=now + timedelta(hours=12),
                created_at=now - timedelta(minutes=11),
                started_at=now - timedelta(minutes=11),
                migration_id=mig.id,
            )
            db.add(parent)
            await db.flush()
            for position, name in enumerate(m.STEPS[m.TYPE_SWITCH]):
                db.add(OperationStep(operation_id=parent.id, name=name, position=position))
            source = await db.scalar(
                select(BackupCopy).where(BackupCopy.kind != CopyKind.MIGRATION.value)
            )
            assert source is not None
            assert await locks.try_acquire(
                db,
                parent.id,
                [
                    (LockResource.NODE, mig.origin_node_id, LockMode.EXCLUSIVE),
                    (LockResource.NODE, mig.target_node_id, LockMode.EXCLUSIVE),
                    (LockResource.REPOSITORY, source.repository_id, LockMode.SHARED),
                ],
            )
            mig.source_copy_id = source.id
            mig.switch_operation_id = parent.id
            version = await bundles.latest(db, mig.stack_id)
            if mig.final_copy_id is not None:
                final = await db.get(BackupCopy, mig.final_copy_id)
                assert final is not None
                final.meta_snapshot_id = snap("metadata of the final copy")
                final.definition_version_id = version.id if version else None
            mig.result = {
                "stretch": str(parent.id),
                "children": [],
                "repository_id": str(source.repository_id),
                "after_checks": "precopied",
                "precopy": {"definition_version_id": str(version.id) if version else None},
                **({} if before_stop else {"stopped": True}),
                **(bag or {}),
            }
            await db.commit()

    call(env.client, go)
    return mid


def go_on(env: Any, mid: str) -> None:
    """The migration continues from where it was seeded."""
    migrations = runtime_of(env.client).migrations
    assert migrations is not None

    async def go() -> None:
        migrations.spawn(migrations.advance(UUID(mid)))

    call(env.client, go)


def add_child(env: Any, mid: str, type_: str, node_id: str, **values: Any) -> str:
    """A child operation of the running switch as an earlier pass of the step left it."""
    runtime = runtime_of(env.client)

    async def go() -> str:
        now = utcnow()
        async with runtime.session_factory() as db:
            mig = await db.get(StackMigration, UUID(mid))
            assert mig is not None
            op = Operation(
                type=type_,
                node_id=UUID(node_id),
                stack_id=mig.stack_id,
                parent_id=mig.switch_operation_id,
                migration_id=mig.id,
                requested_by="system",
                **{
                    "status": OperationStatus.SUCCEEDED.value,
                    "params": {},
                    "deadline_at": now,
                    "created_at": now - timedelta(minutes=2),
                    "sent_at": now - timedelta(minutes=2),
                    "finished_at": now - timedelta(minutes=1),
                    **values,
                },
            )
            db.add(op)
            await db.commit()
            return str(op.id)

    result: str = call(env.client, go)
    return result


def lose(env: Any, monkeypatch: pytest.MonkeyPatch, node_id: str, days: float = 2) -> set[str]:
    """The node is not connected and was last seen ``days`` ago. Returns the set of the nodes
    kept away: removing the id from it connects the node again.

    Its connection stays open in the test, so a frame of it still on its way must not count as
    seen after this."""
    from ferryway_central.channel.handler import ChannelSession
    from ferryway_central.migration import model as m

    runtime = runtime_of(env.client)
    away = {node_id}
    real = runtime.channels.get

    def get(wanted: UUID) -> Any:
        return None if str(wanted) in away else real(wanted)

    touch = ChannelSession._touch

    async def seen(self: ChannelSession, wanted: UUID, now: datetime) -> None:
        if str(wanted) not in away:
            await touch(self, wanted, now)

    monkeypatch.setattr(ChannelSession, "_touch", seen)
    monkeypatch.setattr(runtime.channels, "get", get)
    monkeypatch.setattr(m, "CENTRAL_UP", timedelta(0), raising=False)

    async def go() -> None:
        async with runtime.session_factory() as db:
            await db.execute(
                update(Node)
                .where(Node.id == UUID(node_id))
                .values(last_seen_at=utcnow() - timedelta(days=days))
            )
            await db.commit()

    call(env.client, go)
    return away


__all__ = [
    "BIND",
    "FINAL_SNAPSHOT",
    "ITEMS",
    "KEY",
    "POLICIES",
    "STOPPED",
    "VOLUME",
    "add_child",
    "go_on",
    "lose",
    "seed",
    "seed_running",
]
