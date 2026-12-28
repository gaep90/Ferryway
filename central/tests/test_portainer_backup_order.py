# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""A migration step or a restore that finds a backup of its Portainer instance in progress waits
before it stops anything; the backup's side is in ``test_portainer_backup.py``."""

from contextlib import ExitStack
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.db.models import Operation
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_restore import Restore
from ferryway_central.portainer.backup import used_by
from tests import test_migration_flow as mf
from tests import test_restores as rs
from tests.agents import send, wait_until
from tests.helpers import step_up
from tests.restore_fixtures import FakeAgent, add_copy
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import c, env  # noqa: F401 - fixtures
from tests.test_restores import env as restore_env  # noqa: F401 - fixture


class Backup:
    """A backup of the instance, as Portainer's part of it looks to the others."""

    def __init__(self, client: Any, instance_id: UUID) -> None:
        self.client, self.instance_id = client, instance_id
        self.context: Any = None

    def begin(self) -> None:
        async def go() -> None:
            window = runtime_of(self.client).portainer.backup_window(  # type: ignore[union-attr]
                self.instance_id
            )
            self.context = window.open()
            self.context.__enter__()

        call(self.client, go)

    def end(self) -> None:
        async def go() -> None:
            self.context.__exit__(None, None, None)

        call(self.client, go)

    def used(self) -> bool:
        """What the backup reads before it asks Portainer."""

        async def go() -> bool:
            async with runtime_of(self.client).session_factory() as db:
                return await used_by(db, self.instance_id)

        return bool(call(self.client, go))


def running_since(env: Any, type_: str) -> Any:
    return lambda: env.rows(
        select(Operation.id).where(Operation.type == type_, Operation.status == "running")
    )


def left_recheck(env: Any, model: Any) -> Any:
    """The first step, which only reads, is over."""
    return lambda: env.rows(select(model.step))[0] != "recheck"


def test_a_switch_waits_for_the_backup_before_it_stops_the_stack(env: mf.Env) -> None:
    with ExitStack() as stack:
        n = mf.Nodes(env, stack)
        mid = mf.precopied(env, n)
        instance = mf.link_portainer(env.client)
        backup = Backup(env.client, instance)
        assert not backup.used()
        backup.begin()
        r = env.client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
        )
        assert r.status_code == 202, r.text
        wait_until(running_since(env, "migration.switch"), 10)
        assert backup.used()  # a backup that starts now is put off
        with pytest.raises(AssertionError):
            mf._pump(n.agents, left_recheck(env, StackMigration), 1.0)
        backup.end()
        mf.pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        assert n.a.of_type("stack.stop")
        mf.pump(n.agents, lambda: not backup.used())


def test_a_restore_on_another_node_waits_too(restore_env: rs.Env) -> None:
    env = restore_env
    na, nb = rs.two_nodes(env)
    with (
        rs.agent_session(env.agent, na) as (wa, _),
        rs.agent_session(env.agent, nb) as (wb, _),
    ):
        rs.setup_node(env, wa)
        send(wb, rs.pb.Frame(inventory=rs.empty_inventory()))
        copy_id = add_copy(env.client)
        backup = Backup(env.client, mf.link_portainer(env.client, nb.node_id))
        a, b = FakeAgent(wa), FakeAgent(wb, inventory=rs.empty_inventory())
        rid = rs.plan(
            env,
            [a, b],
            stack_id=env.stack_id(),
            copy_id=str(copy_id),
            mode="full_stack",
            target_node_id=nb.node_id,
        )
        checks = env.restore(rid)["checks"]
        backup.begin()
        r = env.client.post(
            f"/api/v1/restores/{rid}/start",
            json={
                "name": "example",
                "accept_warnings": [k["id"] for k in checks if k["level"] == "yellow"],
            },
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        wait_until(running_since(env, "restore"), 10)
        assert backup.used()
        with pytest.raises(AssertionError):
            rs.pump([a, b], left_recheck(env, Restore), 1.0)
        backup.end()
        rs.pump([a, b], lambda: bool(a.of_type("stack.stop")), 20)
