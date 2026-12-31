"""Migration of a stack (phase 2, central side) with fake agents over the channel: checks,
pre-copy, switch, rollback and its gate, confirmation and removal (nothing deleted before it,
M8), back to the old node, refusals, roles, step-up, central restart. Every value is
invented."""

import logging
import threading
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Operation, Stack
from ferryway_central.db.models_destinations import DataGrant, Repository, RepositoryStatus
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy, ResourceLock
from ferryway_central.db.models_restore import StackKeyClaim, StackNodeHistory
from ferryway_central.migration.alerting import MigrationRef
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.agents import add_node, agent_client, send
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Admin,
    Clock,
    complete_setup,
    install_clock,
    login,
    running,
    session_of,
    step_up,
)
from tests.migration_fixtures import (
    MigrationRestic,
    link_portainer,
    migration_agent,
    node_types,
    session,
)
from tests.restore_fixtures import FakeAgent, add_copy, default_answer, ok
from tests.restore_fixtures import pump as _pump
from tests.stage4 import answer_reads
from tests.stage6 import READS, FakeStorage, RecordingAlerts, call, runtime_of


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


class RecordingMigrationAlerts:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def rolled_back(self, ref: MigrationRef, reason: str) -> None:
        self.events.append(("rolled_back", reason))

    async def stack_not_restarted(
        self, ref: MigrationRef, containers: list[str], reason: str
    ) -> None:
        self.events.append(("not_restarted", reason))

    async def stack_restarted(self, ref: MigrationRef) -> None:
        self.events.append(("restarted", ""))

    async def waiting(self, ref: MigrationRef) -> None:
        self.events.append(("waiting", ""))

    async def settled(self, ref: MigrationRef) -> None:
        self.events.append(("settled", ""))


class Env:
    def __init__(self, client: TestClient, agent: TestClient, admin: Admin, c: Clock) -> None:
        self.client, self.agent, self.admin, self.c = client, agent, admin, c
        self.alerts = RecordingMigrationAlerts()
        self.stacks: dict[str, dict[str, Any]] = {}

    def rows(self, statement: Any) -> list[Any]:
        with session_of(self.client) as db:
            return db(statement)

    def get(self, mid: str) -> dict[str, Any]:
        r = self.client.get(f"/api/v1/migrations/{mid}")
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    def state(self, mid: str) -> str:
        """The migration's state, for a condition that is polled: one statement. The page's
        detail (``get``) takes about 20 and 0.1 s of CPU, a third of what a whole switch costs
        when it is asked ten times a second."""
        return str(self.rows(select(StackMigration.state).where(StackMigration.id == UUID(mid)))[0])

    def stack_id(self) -> str:
        return str(self.stacks["compose:example"]["id"])

    def up(self) -> dict[str, str]:
        return step_up(self.c, self.admin.secret)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    caplog.set_level(logging.INFO)
    settings = Settings(
        data_dir=tmp_path / "data", database_url=database_url, metadata_dir=tmp_path / "ferryway"
    )
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        runtime = runtime_of(client)
        runtime.backup_storage = FakeStorage(MigrationRestic(), runtime=runtime)
        runtime.backup_alerts = RecordingAlerts()
        with agent_client(client) as agent:
            e = Env(client, agent, admin, c)
            _ENV[:] = [e]
            runtime.migration_alerts = e.alerts
            yield e
            assert runtime.migrations is not None
            call(client, runtime.migrations.close)
            assert runtime.restores is not None
            call(client, runtime.restores.close)
    _ENV.clear()


def stopped_inventory(inventory_id: str) -> pb.Inventory:
    """The default inventory with every container exited and its policy "no" (a held stack)."""
    inv = fx.default_inventory(inventory_id=inventory_id)
    for s in inv.stacks:
        for ct in s.containers:
            ct.state = "exited"
            ct.restart_policy = "no"
    return inv


class Nodes:
    """Node A holds the stack; node B is the arrival node."""

    def __init__(self, env: Env, stack: ExitStack, **answers: Any) -> None:
        self.na = add_node(env.client, env.agent, env.c, env.admin, "node-example")
        self.nb = add_node(env.client, env.agent, env.c, env.admin, "node-example-b")
        self.wa = stack.enter_context(session(env.agent, self.na))
        self.wb = stack.enter_context(session(env.agent, self.nb))
        send(self.wa, pb.Frame(inventory=fx.default_inventory()))
        answer_reads(self.wa, READS)
        send(self.wb, pb.Frame(inventory=fx.inventory([], inventory_id="inv-empty")))

        def ready() -> bool:
            r = env.client.get("/api/v1/stacks")
            env.stacks = {s["key"]: s for s in r.json()}
            return len(env.stacks) >= 2 and all(
                s["definition_read_at"] for s in env.stacks.values()
            )

        from tests.agents import wait_until

        wait_until(ready, 30.0)  # definition reads are processed in tasks: slow under load
        link_portainer(env.client, self.na.node_id, self.nb.node_id)
        add_copy(env.client)
        self.a = migration_agent(self.wa, answers.get("a"))
        self.b = migration_agent(self.wb, answers.get("b"))
        self.b.inventory = fx.inventory([], inventory_id="inv-empty")
        recreate = self.b.answers.get("restore.stack.recreate", default_answer)

        def recreated(op: pb.Operation) -> pb.OperationResult | None:
            self.b.inventory = fx.default_inventory(inventory_id="inv-b-after")
            return recreate(op)

        self.b.answers["restore.stack.recreate"] = recreated
        stop = self.a.answers.get("stack.stop", default_answer)

        def stopped(op: pb.Operation) -> pb.OperationResult | None:
            self.a.inventory = stopped_inventory("inv-a-stopped")
            return stop(op)

        self.a.answers["stack.stop"] = stopped

    @property
    def agents(self) -> list[FakeAgent]:
        return [self.a, self.b]


def plan(env: Env, n: Nodes, **more: Any) -> str:
    r = env.client.post(
        "/api/v1/migrations",
        json={"stack_id": env.stack_id(), "target_node_id": n.nb.node_id, **more},
    )
    assert r.status_code == 201, r.text
    mid = str(r.json()["migration_id"])
    pump(n.agents, lambda: env.state(mid) == "ready")
    return mid


def accept_all(env: Env, mid: str) -> dict[str, Any]:
    body = env.get(mid)
    yellow = [f"{c['check']}.{c['outcome']}" for c in body["checks"] if c["level"] == "yellow"]
    r = env.client.patch(f"/api/v1/migrations/{mid}", json={"choices": {"accepted": yellow}})
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def precopied(env: Env, n: Nodes, **more: Any) -> str:
    mid = plan(env, n, **more)
    body = accept_all(env, mid)
    assert [c for c in body["checks"] if c["level"] == "red"] == [], body["checks"]
    r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
    assert r.status_code == 202, r.text
    pump(n.agents, lambda: env.state(mid) == "precopied", 30)
    accept_all(env, mid)
    return mid


def switched(env: Env, n: Nodes, **more: Any) -> str:
    mid = precopied(env, n, **more)
    r = env.client.post(
        f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
    )
    assert r.status_code == 202, r.text
    pump(
        n.agents,
        lambda: (
            env.state(mid) in ("pending_confirmation", "rolled_back", "rollback_failed")
            and env.get(mid)["can"]["confirm"] in (True, False)
            and not any(s["state"] == "running" for s in env.get(mid)["steps"])
        ),
        40,
    )
    return mid


_ENV: list[Env] = []  # the environment of the running test, for the message of a failed pump


def pump(agents: list[FakeAgent], until: Any, timeout: float = 20.0) -> None:
    """As the restore tests' pump; on a timeout the migration's detail is in the message."""
    try:
        _pump(agents, until, timeout)
    except AssertionError:
        env = _ENV[-1]
        rows = env.rows(select(StackMigration))
        details = [env.get(str(r.id)) for r in rows]
        brief = [
            {k: d[k] for k in ("state", "failure_reason", "failure_step", "steps", "children")}
            for d in details
        ]
        raise AssertionError(f"condition not reached in time: {brief}") from None


def post_pumping(env: Env, agents: list[FakeAgent], url: str, body: dict[str, Any]) -> Any:
    """A request that waits for a node's inventory while the fake agents answer."""
    out: list[Any] = []
    headers = env.up()
    worker = threading.Thread(
        target=lambda: out.append(env.client.post(url, json=body, headers=headers))
    )
    worker.start()
    _pump(agents, lambda: bool(out), 60)
    worker.join()
    return out[0]


def states(env: Env, mid: str) -> dict[str, str]:
    return {s["name"]: s["state"] for s in env.get(mid)["steps"]}


# --- tests ------------------------------------------------------------------------------------


def test_hello_types_and_targets(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        assert node_types(env.client, n.nb.node_id) is not None
        old = add_node(env.client, env.agent, env.c, env.admin, "node-example-c")
        stack.enter_context(session(env.agent, old, types=["backup", "inventory"]))
        link_portainer(env.client, old.node_id)
        r = env.client.get("/api/v1/migrations/targets", params={"stack_id": env.stack_id()})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["migratable"] == {"ok": True, "reason": None}
        by_name = {t["name"]: t for t in body["targets"]}
        assert by_name["node-example-b"]["eligible"] is True
        assert by_name["node-example-c"]["reason"] == "agent_too_old"
        r = env.client.post(
            "/api/v1/migrations", json={"stack_id": env.stack_id(), "target_node_id": old.node_id}
        )
        assert r.status_code == 409 and r.json()["code"] == "target_not_eligible", r.text


def test_switch_confirm_and_cleanup(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = plan(env, n)
        body = env.get(mid)
        ids = {f"{c['check']}.{c['outcome']}": c["level"] for c in body["checks"]}
        assert ids.get("ports.free") == "green" and ids.get("images.copy") == "green", ids
        assert "red" not in ids.values(), body["checks"]
        # The pre-copy is refused while a yellow row is not accepted.
        if "yellow" in ids.values():
            r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
            assert r.status_code == 409 and r.json()["code"] == "warnings_not_accepted", r.text
        accept_all(env, mid)
        r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "precopied", 30)
        creates = n.b.of_type("restore.volume.create")
        assert creates and all(
            dict(op.restore_volume_create.labels)["io.ferryway.migration"] == mid for op in creates
        )
        data = n.b.of_type("restore.data")[0].restore_data
        assert data.stack_key == "" and data.repository.password
        assert not n.a.of_type("stack.stop"), "the pre-copy never stops the stack"
        # A restore and a destination change are refused while the migration is open.
        copy_id = env.rows(select(BackupCopy.id))[0]
        r = env.client.post(
            "/api/v1/restores",
            json={
                "stack_id": env.stack_id(),
                "copy_id": str(copy_id),
                "mode": "new_volumes",
                "target_node_id": n.na.node_id,
            },
        )
        assert r.status_code == 409 and r.json()["code"] == "migration_open", r.text
        # Switch: typed name and step-up.
        accept_all(env, mid)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "wrong"}, headers=env.up()
        )
        assert r.status_code == 422 and r.json()["code"] == "name_mismatch", r.text
        r = env.client.post(f"/api/v1/migrations/{mid}/switch", json={"name": "example"})
        assert r.status_code in (401, 403), r.text
        r = env.client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
        )
        assert r.status_code == 202, r.text
        pump(
            n.agents,
            lambda: (
                env.state(mid) == "pending_confirmation" and states(env, mid).get("close") == "done"
            ),
            40,
        )
        stop = n.a.of_type("stack.stop")[0].stack_stop
        assert stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE and stop.set_restart_policy_no
        final = n.a.of_type("migration.copy")[-1].migration_copy
        assert final.mode == pb.MIGRATION_COPY_MODE_FINAL
        assert final.hold_operation_id == n.a.of_type("stack.stop")[0].operation_id
        assert final.backup.downtime_limit_s > 0 and final.migration_id == mid
        assert n.b.of_type("restore.stack.recreate")
        stack_row = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack_row.node_id) == n.nb.node_id and stack_row.key == "compose:example"
        history = env.rows(select(StackNodeHistory))
        assert [(str(h.to_node_id), h.reason) for h in history] == [(n.nb.node_id, "migration")]
        claims = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert [(str(cl.node_id), cl.kind, str(cl.migration_id)) for cl in claims] == [
            (n.na.node_id, "remnant", mid)
        ]
        copies = env.rows(select(BackupCopy).where(BackupCopy.migration_id == UUID(mid)))
        assert copies and not any(cp.hot for cp in copies)
        # M8: nothing deleted on the old node before the confirmation.
        assert not n.a.of_type("stack.remove")
        assert not env.rows(select(ResourceLock))
        body = env.get(mid)
        assert body["can"]["confirm"] and body["can"]["return"] and not body["can"]["cancel"]
        assert body["downtime_ms"] is not None and body["left"]["node_id"] == n.na.node_id
        # Confirmation (name + step-up), then the removal on the old node.
        r = post_pumping(env, n.agents, f"/api/v1/migrations/{mid}/confirm", {"name": "example"})
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "closed", 30)
        removal = n.a.of_type("stack.remove")[0].stack_remove
        assert removal.stack_key == "compose:example"
        assert removal.hold_operation_id == n.a.of_type("stack.stop")[0].operation_id
        assert "example_pgdata" in removal.volumes and removal.remove_project_networks
        row = env.rows(select(StackMigration))[0]
        assert row.confirmed_at is not None and row.closed_at is not None
        assert not env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        actions = [e.action for e in env.rows(select(AuditEntry))]
        for action in (
            "migration.plan",
            "migration.precopy",
            "migration.switch",
            "migration.confirm",
        ):
            assert action in actions, actions
        assert ("settled", "") in env.alerts.events
        # Grants: write on the old node for the copies, read on the arrival node.
        grants = {(g.mode, str(g.node_id)) for g in env.rows(select(DataGrant))}
        assert ("write", n.na.node_id) in grants and ("read", n.nb.node_id) in grants


def _unhealthy(op: pb.Operation) -> pb.OperationResult:
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        detail="not_healthy",
        restore_stack_recreate=pb.RestoreStackRecreateResult(
            failure=pb.RESTORE_FAILURE_NOT_HEALTHY,
            stack_key="compose:example",
            containers=[pb.RestoreContainerState(name="example-app-1", status="exited")],
        ),
    )


def test_rollback_waits_for_the_arrival_stop(env: Env) -> None:
    arrival_stop: list[pb.Operation] = []

    def stop_later(op: pb.Operation) -> pb.OperationResult | None:
        arrival_stop.append(op)
        return None

    with ExitStack() as stack:
        n = Nodes(
            env,
            stack,
            b={"restore.stack.recreate": _unhealthy, "stack.stop": stop_later},
        )
        mid = precopied(env, n)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(arrival_stop), 40)
        for _ in range(20):
            n.a.step(0.05)
            n.b.step(0.05)
        # The gate: nothing is started on the old node while the arrival stop has no outcome.
        assert not n.a.of_type("stack.start")
        assert env.get(mid)["state"] == "rolling_back"
        stop = arrival_stop[0].stack_stop
        assert stop.purpose == pb.STACK_HOLD_PURPOSE_RELOCATE and stop.set_restart_policy_no
        send(
            n.wb,
            pb.Frame(
                operation_result=ok(
                    arrival_stop[0],
                    stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_NONE, held=True),
                )
            ),
        )
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 30)
        body = env.get(mid)
        assert body["failure_reason"] == "not_healthy" and body["failure_step"] == "recreate"
        start = n.a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD and start.restore_restart_policy
        assert start.hold_operation_id == n.a.of_type("stack.stop")[0].operation_id
        removal = n.b.of_type("stack.remove")[0].stack_remove
        assert removal.stack_key == "compose:example" and not removal.volumes
        assert ("rolled_back", "not_healthy") in env.alerts.events
        stack_row = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack_row.node_id) == n.na.node_id
        assert body["can"]["switch"] and body["can"]["precopy"] and body["can"]["cancel"]
        # Cancel ends the migration; the reserved claim closes.
        r = env.client.post(f"/api/v1/migrations/{mid}/cancel")
        assert r.status_code == 200 and r.json()["state"] == "cancelled", r.text
        assert not env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert env.get(mid)["can"]["retry"]


def test_back_to_the_old_node(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = switched(env, n)
        assert env.get(mid)["state"] == "pending_confirmation"
        r = env.client.post(
            f"/api/v1/migrations/{mid}/return",
            json={"name": "example", "copy_first": False},
            headers=env.up(),
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "returned", 30)
        assert n.b.of_type("stack.stop"), "the new node's stack is stopped first"
        start = n.a.of_type("stack.start")[-1].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD
        stack_row = env.rows(select(Stack).where(Stack.id == UUID(env.stack_id())))[0]
        assert str(stack_row.node_id) == n.na.node_id
        reasons = [h.reason for h in env.rows(select(StackNodeHistory))]
        assert sorted(reasons) == ["migration", "migration_return"]
        claims = env.rows(select(StackKeyClaim).where(StackKeyClaim.closed_at.is_(None)))
        assert [(str(cl.node_id), cl.kind) for cl in claims] == [(n.nb.node_id, "remnant")]
        # P31: nothing removed on the new node until "Remove what was left".
        assert not n.b.of_type("stack.remove")
        body = env.get(mid)
        assert body["can"]["remove_prepared"] and body["can"]["retry"]
        r = env.client.post(f"/api/v1/migrations/{mid}/remove-prepared", json={"name": "example"})
        assert r.status_code in (401, 403), r.text  # after a return: step-up too
        r = env.client.post(
            f"/api/v1/migrations/{mid}/remove-prepared",
            json={"name": "example"},
            headers=env.up(),
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 20)
        removal = n.b.of_type("stack.remove")[0].stack_remove
        assert removal.stack_key == "compose:example" and removal.hold_operation_id


def test_first_copy_creates_the_repository(env: Env) -> None:
    """A stack never copied: its repository row exists but was never created on the
    destination. The checks do not block (no red ``repository`` row), and the pre-copy opens
    (creates) the repository before its hot copy, as a backup does."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        runtime = runtime_of(env.client)

        async def never_created() -> None:
            async with runtime.session_factory() as db:
                await db.execute(delete(BackupCopy))
                await db.execute(
                    update(Repository).values(status=RepositoryStatus.MISSING.value, restic_id=None)
                )
                await db.commit()

        call(env.client, never_created)
        # The fixture stack has a database (its first copy is a stage 6 backup, which opens
        # the repository itself): marked as without one, the pre-copy makes a hot copy.
        r = env.client.patch(f"/api/v1/stacks/{env.stack_id()}", json={"has_database": False})
        assert r.status_code == 200 and r.json()["has_database"] is False, r.text
        mid = plan(env, n)
        ids = {f"{c['check']}.{c['outcome']}": c["level"] for c in env.get(mid)["checks"]}
        assert not [i for i in ids if i.startswith("repository.")], ids
        assert ids.get("copy_source.hot") == "green", ids
        accept_all(env, mid)
        storage = runtime.backup_storage
        assert isinstance(storage, FakeStorage)
        opened: list[UUID] = []

        async def ensure(repository_id: UUID) -> None:
            """As the real storage: ``restic init``, then the row is ready with its id."""
            opened.append(repository_id)
            async with runtime.session_factory() as db:
                await db.execute(
                    update(Repository)
                    .where(Repository.id == repository_id)
                    .values(status=RepositoryStatus.READY.value, restic_id="0" * 64)
                )
                await db.commit()

        storage.ensure_repository = ensure  # type: ignore[method-assign]
        r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "precopied", 30)
        assert opened, "the repository was not opened before the hot copy"
        assert env.get(mid)["precopy"]["hot"] is True
        assert "migration.copy" in [c["type"] for c in env.get(mid)["children"]]


def test_observer_and_backups_during_a_stretch(env: Env) -> None:
    hold: list[pb.Operation] = []

    def data_later(op: pb.Operation) -> pb.OperationResult | None:
        hold.append(op)
        return None

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.data": data_later})
        mid = plan(env, n)
        accept_all(env, mid)
        r = env.client.post(f"/api/v1/migrations/{mid}/precopy")
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(hold), 30)
        r = env.client.post(f"/api/v1/stacks/{env.stack_id()}/backup")
        assert r.status_code == 409 and r.json()["code"] == "migration_in_progress", r.text
        r = env.client.get(f"/api/v1/stacks/{env.stack_id()}")
        assert r.json()["migration"] == {"id": mid, "state": "precopying"}
        ops = env.client.get("/api/v1/operations").json()["items"]
        assert any(o["migration_id"] == mid for o in ops)
        overview = env.client.get("/api/v1/overview").json()
        assert [m["id"] for m in overview["migrations"]["running"]] == [mid]
        # Cancel during the pre-copy: the running child is cancelled, the migration ends.
        r = env.client.post(f"/api/v1/migrations/{mid}/cancel")
        assert r.status_code == 200, r.text
        pump(n.agents, lambda: hold[0].operation_id in n.b.cancels, 20)
        send(
            n.wb,
            pb.Frame(
                operation_result=pb.OperationResult(
                    operation_id=hold[0].operation_id,
                    outcome=pb.OPERATION_OUTCOME_CANCELLED,
                    restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_CANCELLED),
                )
            ),
        )
        pump(n.agents, lambda: env.state(mid) == "cancelled", 20)
        assert env.get(mid)["prepared"]["volumes"]


def test_central_restart_during_the_final_copy_rolls_back(env: Env) -> None:
    pending: list[pb.Operation] = []

    def final_later(op: pb.Operation) -> pb.OperationResult | None:
        if op.migration_copy.mode == pb.MIGRATION_COPY_MODE_FINAL:
            pending.append(op)
            return None
        from tests.migration_fixtures import copy_answer

        return copy_answer(op)

    with ExitStack() as stack:
        n = Nodes(env, stack, a={"migration.copy": final_later})
        mid = precopied(env, n)
        r = env.client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(pending), 30)
        runtime = runtime_of(env.client)
        assert runtime.migrations is not None
        call(env.client, runtime.migrations.recover)
        from tests.migration_fixtures import copy_answer

        result = copy_answer(pending[0])
        result.operation_id = pending[0].operation_id
        send(n.wa, pb.Frame(operation_result=result))
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 30)
        body = env.get(mid)
        assert body["failure_reason"] == "central_restarted", body
        assert not n.b.of_type("restore.stack.recreate")
        assert n.a.of_type("stack.start")
        op = env.rows(select(Operation).where(Operation.type == "migration.switch"))[0]
        assert op.status == "failed"


class _Held:
    def __init__(self, cutoff: Any) -> None:
        self.at = cutoff

    async def held(self, db: Any) -> bool:
        return True

    async def cutoff(self, db: Any) -> Any:
        return self.at


def test_leak_reminder_and_recovery_hold(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    from datetime import timedelta

    from ferryway_central.clock import utcnow
    from tests import secrets_fixtures as sx

    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = switched(env, n)
        runtime = runtime_of(env.client)
        assert runtime.keys is not None and runtime.migrations is not None
        repo_id = env.rows(select(BackupCopy.repository_id))[0]
        password = runtime.keys.repository_password(repo_id)
        texts = [
            env.client.get(f"/api/v1/migrations/{mid}").text,
            env.client.get("/api/v1/migrations").text,
            caplog.text,
            repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
            repr(
                [
                    (r.result, r.preflight, r.items, r.choices, r.arrival_objects)
                    for r in env.rows(select(StackMigration))
                ]
            ),
            repr([(o.params, o.result) for o in env.rows(select(Operation))]),
        ]
        for text in texts:
            for secret in (password, sx.INLINE_SECRET, sx.CIFS_SECRET, sx.DOTENV_SECRET):
                assert secret not in text
        # Seven days without a confirmation: one reminder, not repeated.
        migrations = runtime.migrations

        async def age() -> None:
            async with runtime.session_factory() as db:
                row = await db.get(StackMigration, UUID(mid))
                assert row is not None
                row.switched_at = utcnow() - timedelta(days=8)
                await db.commit()
            await migrations.sweep()
            await migrations.sweep()

        call(env.client, age)
        assert env.alerts.events.count(("waiting", "")) == 1
        assert env.get(mid)["waiting_days"] == 8
        # While the central is held after a recovery: every action is refused but "start on
        # the old node anyway", and the page offers nothing.
        runtime.recovery_hold = _Held(utcnow() - timedelta(days=1))  # type: ignore[assignment]
        body = env.get(mid)
        assert not any(body["can"].values()), body["can"]
        r = env.client.post(
            f"/api/v1/migrations/{mid}/return",
            json={"name": "example", "copy_first": False},
            headers=env.up(),
        )
        assert r.status_code == 409 and r.json()["code"] == "recovery_hold", r.text
        r = env.client.post(
            "/api/v1/migrations",
            json={"stack_id": env.stack_id(), "target_node_id": n.na.node_id},
        )
        assert r.status_code == 409 and r.json()["code"] == "recovery_hold", r.text


def test_overlapping_sweeps_send_one_reminder(env: Env) -> None:
    import asyncio
    from datetime import timedelta

    from ferryway_central.clock import utcnow

    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = switched(env, n)
        runtime = runtime_of(env.client)
        assert runtime.migrations is not None
        migrations = runtime.migrations

        async def overlap() -> None:
            async with runtime.session_factory() as db:
                row = await db.get(StackMigration, UUID(mid))
                assert row is not None
                row.switched_at = utcnow() - timedelta(days=8)
                await db.commit()
            await asyncio.gather(*(migrations.sweep() for _ in range(6)))

        call(env.client, overlap)
        assert env.alerts.events.count(("waiting", "")) == 1


def test_expiry_leaves_a_migration_that_is_being_started(env: Env) -> None:
    """The sweep must not overwrite a state another transaction is changing."""
    import asyncio
    from datetime import timedelta

    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = plan(env, n)
        runtime = runtime_of(env.client)
        assert runtime.migrations is not None
        migrations = runtime.migrations

        async def start_while_expiring() -> str:
            async with runtime.session_factory() as db:
                row = await db.get(StackMigration, UUID(mid), with_for_update=True)
                assert row is not None and row.expires_at is not None
                late = row.expires_at + timedelta(seconds=1)
                row.state = "precopying"
                await db.flush()
                sweep = asyncio.ensure_future(migrations.sweep(late))
                await asyncio.sleep(1)
                await db.commit()
            await sweep
            async with runtime.session_factory() as db:
                row = await db.get(StackMigration, UUID(mid))
                assert row is not None
                return row.state

        assert call(env.client, start_while_expiring) == "precopying"


def test_rollback_blocked_then_start_on_the_old_node(env: Env) -> None:
    def stop_fails(op: pb.Operation) -> pb.OperationResult:
        return pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_stop=pb.StackStopResult(failure=pb.STACK_FAILURE_STOP),
        )

    with ExitStack() as stack:
        n = Nodes(env, stack, b={"restore.stack.recreate": _unhealthy, "stack.stop": stop_fails})
        mid = switched(env, n)
        body = env.get(mid)
        assert body["state"] == "rollback_failed", body["failure_reason"]
        assert ("not_restarted", "rollback_blocked") in env.alerts.events
        assert not n.a.of_type("stack.start"), "the gate keeps the old stack down"
        assert body["can"]["start_origin"]
        # The arrival node shows nothing of the key running: the start is allowed.
        n.b.inventory = stopped_inventory("inv-b-stopped")
        r = post_pumping(
            env, n.agents, f"/api/v1/migrations/{mid}/start-origin", {"name": "example"}
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.a.of_type("stack.start")), 20)
        start = n.a.of_type("stack.start")[0].stack_start
        assert start.mode == pb.STACK_START_MODE_HELD
        assert start.hold_operation_id == n.a.of_type("stack.stop")[0].operation_id
        pump(n.agents, lambda: ("restarted", "") in env.alerts.events, 20)
        assert env.get(mid)["state"] == "rolled_back"
