"""A migration put in the database in a given state, for the tests that start after the switch:
the whole way through the checks, the pre-copy and the switch takes most of a flow test's time.
Every value is invented."""

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select, update

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Node, Operation, OperationStatus, Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy, CopyKind, CopyStatus
from ferryway_central.db.models_restore import ClaimKind, StackKeyClaim
from tests.migration_fixtures import snap
from tests.stage6 import call, runtime_of

KEY = "compose:example"
VOLUME = "example_pgdata"
BIND = "/srv/example/config"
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


def lose(env: Any, monkeypatch: pytest.MonkeyPatch, node_id: str, days: float = 2) -> set[str]:
    """The node is not connected and was last seen ``days`` ago. Returns the set of the nodes
    kept away: removing the id from it connects the node again."""
    from ferryway_central.migration import model as m

    runtime = runtime_of(env.client)
    away = {node_id}
    real = runtime.channels.get

    def get(wanted: UUID) -> Any:
        return None if str(wanted) in away else real(wanted)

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
    "lose",
    "seed",
]
