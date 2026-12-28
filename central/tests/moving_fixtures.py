"""Nodes, agents and a Portainer that agree with each other: containers that an agent stops or
starts, and those Portainer starts, are the same ones. A stack that runs on two nodes at any
moment is a violation, as is every call of ``MovingPortainer.violations``. Invented values."""

from contextlib import ExitStack
from typing import Any
from uuid import UUID

import httpx2 as httpx
from sqlalchemy import select

from ferryway_central.db.models import Operation
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.fake_portainer import MovingPortainer, git_stack, stack_record
from tests.restore_fixtures import default_answer
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import Env, Nodes, pump, stopped_inventory

STACK = 5


class World:
    """The stack ``example``, Portainer's number 5, on node A (environment 1); node B is
    environment 2 of the same Portainer."""

    def __init__(
        self, env: Env, stack: ExitStack, *, version: str = "2.45.5", git: bool = True, **kw: Any
    ) -> None:
        from tests.test_migration_routes import change, in_portainer

        self.env = env
        self.n = Nodes(env, stack)
        self.p = MovingPortainer(version)
        self.p.fake.key = "test-only-portainer-key"
        self.p.fake.stacks = [
            git_stack(STACK, "example", 1, version=version, **kw)
            if git
            else stack_record(STACK, "example", 1, version=version)
        ]
        self.p.fake.stacks[0]["ProjectPath"] = "/srv/example/app"  # as the containers' labels
        runtime = runtime_of(env.client)
        assert runtime.portainer is not None
        runtime.portainer.transport = lambda _a: httpx.MockTransport(self.p.handle)
        self.instance = in_portainer(env, STACK)
        change(env, _version(self.instance, version))
        self.log: list[str] = []
        self.p.running = {(STACK, 1)}
        self.p.on_start = self._portainer_started
        for endpoint, agent in ((1, self.n.a), (2, self.n.b)):
            for type_ in ("stack.stop", "stack.start", "stack.remove", "restore.stack.recreate"):
                agent.answers[type_] = self._acting(endpoint, agent.answers.get(type_))
        stack.callback(self.check)

    def proxied(self, status: int, answers: int | None = None) -> None:
        """A reverse proxy that answers by itself, in plain text, while Portainer is away:
        ``answers`` times, or until :meth:`direct`."""
        left = [answers]

        def handle(request: httpx.Request) -> Any:
            if left[0] is not None:
                if left[0] == 0:
                    return self.p.handle(request)
                left[0] -= 1
            return httpx.Response(status, text=f"{status} from the proxy")

        self._transport(handle)

    def direct(self) -> None:
        self._transport(self.p.handle)

    def _transport(self, handle: Any) -> None:
        portainer = runtime_of(self.env.client).portainer
        assert portainer is not None
        portainer.transport = lambda _a: httpx.MockTransport(handle)

    def _acting(self, endpoint: int, answer: Any) -> Any:
        def act(op: pb.Operation) -> pb.OperationResult | None:
            self.log.append(f"{op.type}@{endpoint}")
            result: pb.OperationResult | None = (answer or default_answer)(op)
            if result is None or result.outcome != pb.OPERATION_OUTCOME_SUCCEEDED:
                return result
            if op.type in ("stack.stop", "stack.remove"):
                self.stopped(endpoint)
            elif op.type == "restore.stack.recreate" or (
                op.stack_start.mode != pb.STACK_START_MODE_CHECK
            ):
                self.started(endpoint)
            return result

        return act

    def started(self, endpoint: int) -> None:
        self.p.running.add((STACK, endpoint))
        self._show(endpoint)
        if len({e for _, e in self.p.running}) > 1:
            self.p.violations.append(f"the stack runs on two nodes ({self.log})")

    def stopped(self, endpoint: int) -> None:
        self.p.running.discard((STACK, endpoint))
        self._show(endpoint)

    def _show(self, endpoint: int) -> None:
        agent = self.n.a if endpoint == 1 else self.n.b
        agent.inventory = (
            fx.default_inventory(inventory_id=f"inv-{endpoint}-up")
            if (STACK, endpoint) in self.p.running
            else stopped_inventory(f"inv-{endpoint}-down")
        )

    def _portainer_started(self, endpoint: int) -> None:
        self.log.append(f"portainer@{endpoint}")
        self.started(endpoint)

    @property
    def record(self) -> dict[str, Any]:
        found = self.p.record(STACK)
        assert found is not None
        return found

    @property
    def runs_on(self) -> set[int]:
        return {e for _, e in self.p.running}

    def read_definition(self) -> None:
        """As every inventory does in time: from Portainer, now that the stack is its own."""
        ops, stack_id = runtime_of(self.env.client).ops, UUID(self.env.stack_id())
        assert ops is not None

        async def ask() -> UUID:
            return (await ops.request_definition_read(stack_id, "test"))[0]

        op_id = call(self.env.client, ask)
        done = select(Operation.status).where(Operation.id == op_id)
        pump(self.n.agents, lambda: self.env.rows(done) == ["succeeded"], 20)

    def row(self, mid: str) -> StackMigration:
        async def go() -> StackMigration:
            async with runtime_of(self.env.client).session_factory() as db:
                found = await db.get(StackMigration, UUID(mid))
                assert found is not None
                return found

        row: StackMigration = call(self.env.client, go)
        return row

    def seeded(self, **values: Any) -> dict[str, Any]:
        """Columns of a migration of this stack (for ``seed`` and ``seed_running``)."""
        return {
            "origin_portainer_stack_id": STACK,
            "origin_portainer_instance_id": self.instance,
            **values,
        }

    def check(self) -> None:
        assert self.p.violations == []


def _version(instance: UUID, version: str) -> Any:
    from sqlalchemy import update

    from ferryway_central.db.models import PortainerInstance

    return (
        update(PortainerInstance)
        .where(PortainerInstance.id == instance)
        .values(version=version, last_error=None)
    )
