"""Portainer environment and stack matching (every :data:`INTERVAL` and when an instance is
saved), and the reads other modules need (environments, stack part of a definition).

Environment matching: for every instance, ``GET /api/endpoints``, then for each supported
environment (``Type`` 1, 2 or 4) ``GET /api/endpoints/{id}/docker/info`` -> ``ID``, compared with
the engine ID each node reported in Hello. An engine ID present on two nodes or in two
environments (cloned hosts, two environments on one agent, a socket and an agent environment on
one engine; K9) gives no match and ``duplicate_engine_id`` on the nodes. Environments whose
``docker/info`` fails are skipped. An unreachable instance keeps its earlier links, and so
does a node whose environment is still listed but down or whose ``docker/info`` failed (its
engine ID is then unknown, not different). A node whose link is removed gets its stacks back
to plain Compose projects, and they are read again.

Stack matching (K3): ``GET /api/stacks?filters={"EndpointID":<id>}``; a Compose project
matches a Portainer stack (``Type`` 2) when ``EndpointId`` is the node's environment, ``Name``
equals the project label (both lower case) and ``ProjectPath`` equals the ``working_dir``
label. A project started by hand with the same name fails the third test.

Never inside a database transaction: snapshots are read, the transaction ends, Portainer is
called, and the results are written in a new transaction.
"""

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx2 as httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.audit import SYSTEM
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Component,
    Node,
    NodeStatus,
    PortainerInstance,
    PortainerMatch,
    Stack,
    StackKind,
    StackStatus,
)
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.inventory.apply import working_dir
from ferryway_central.operations.dispatcher import OperationRefusedError
from ferryway_central.portainer import elsewhere
from ferryway_central.portainer.client import (
    STACK_TYPE_COMPOSE,
    STATUS_UP,
    BackupWindow,
    Environment,
    PortainerClient,
    PortainerError,
    PortainerStack,
)
from ferryway_central.runtime import Runtime
from ferryway_central.security import crypto

log = logging.getLogger(__name__)

INTERVAL = timedelta(minutes=5)
TRIGGER_DELAY = timedelta(seconds=1)
"""Triggers within this delay (every node connecting after a restart...) share one run. Read
when a :class:`PortainerSync` is created (tests set it to zero and wait with :meth:`idle`)."""


@dataclass(frozen=True, repr=False)
class InstanceAccess:
    """What a client needs; ``api_key`` in clear (never logged: ``repr`` hides it)."""

    id: UUID
    name: str
    url: str
    api_key: str = field(repr=False)
    allow_http: bool
    pinned_cert_pem: str | None
    ca_pem: str | None

    def __repr__(self) -> str:
        return f"InstanceAccess(name={self.name!r})"


@dataclass(frozen=True)
class EnvironmentView:
    """An environment with its engine ID (supported, up environments only) and linked node."""

    environment: Environment
    engine_id: str | None


TransportFactory = Callable[[InstanceAccess], httpx.AsyncBaseTransport]


def access_of(row: PortainerInstance, key: bytes) -> InstanceAccess:
    return InstanceAccess(
        id=row.id,
        name=row.name,
        url=row.url,
        api_key=crypto.unseal(key, row, "api_key").decode("utf-8"),
        allow_http=row.allow_http,
        pinned_cert_pem=row.pinned_cert_pem,
        ca_pem=row.ca_pem,
    )


class PortainerSync:
    def __init__(self, runtime: Runtime, transport: TransportFactory | None = None) -> None:
        self.runtime = runtime
        self.transport = transport
        self._tasks: set[asyncio.Task[Any]] = set()
        self._lock = asyncio.Lock()
        self._pending = False
        self.trigger_delay = TRIGGER_DELAY
        self._write_locks: dict[UUID, asyncio.Lock] = {}
        self._backup_windows: dict[UUID, BackupWindow] = {}

    # --- plumbing --------------------------------------------------------------------------

    def client(self, access: InstanceAccess) -> PortainerClient:
        return PortainerClient(
            access.url,
            access.api_key,
            allow_http=access.allow_http,
            pinned_cert_pem=access.pinned_cert_pem,
            ca_pem=access.ca_pem,
            transport=self.transport(access) if self.transport is not None else None,
            backups=self.backup_window(access.id),
        )

    def backup_window(self, instance_id: UUID) -> BackupWindow:
        """When a backup of the instance's configuration runs inside Portainer."""
        return self._backup_windows.setdefault(instance_id, BackupWindow())

    def write_lock(self, instance_id: UUID) -> asyncio.Lock:
        """Held by a backup of the instance's configuration, and by a migration while it pauses
        or puts back Git updates: Portainer makes every write wait for the backup. Never taken
        between the stop of a stack and its start."""
        return self._write_locks.setdefault(instance_id, asyncio.Lock())

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                coro.close()

        task.add_done_callback(done)

    def trigger(self) -> None:
        """Run :meth:`sync_all` soon (after an instance was saved, a node connected...).
        Triggers coalesce: while one run waits to start, further triggers add nothing."""
        if self._pending:
            return
        self._pending = True
        self.spawn(self._triggered())

    async def _triggered(self) -> None:
        try:
            await asyncio.sleep(self.trigger_delay.total_seconds())
        finally:
            self._pending = False
        await self._sync_logged()

    async def _sync_logged(self) -> None:
        try:
            await self.sync_all()
        except Exception:
            log.exception("Portainer matching failed")

    async def idle(self, timeout: float = 5.0) -> None:
        """Wait until no triggered run or definition-read request is pending or running
        (tests: results are checked only once the background work is done)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._tasks:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"{len(self._tasks)} Portainer tasks still running")
            await asyncio.wait(set(self._tasks), timeout=0.05)

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def run(self, every: timedelta = INTERVAL) -> None:
        while True:
            await asyncio.sleep(every.total_seconds())
            await self._sync_logged()

    async def access(self, instance_id: UUID) -> InstanceAccess:
        keys = self.runtime.keys
        if keys is None:
            raise PortainerError("the central is not set up", code="unavailable", status=503)
        async with read_session(self.runtime.session_factory) as db:
            row = await db.get(PortainerInstance, instance_id)
            if row is None:
                raise PortainerError("Portainer instance not found", code="not_found", status=404)
            return access_of(row, keys.db_secrets)

    async def _record(self, instance_id: UUID, version: str | None, error: str | None) -> None:
        async with self.runtime.session_factory() as db:
            row = await db.get(PortainerInstance, instance_id)
            if row is None:
                return
            if error is None:
                row.last_ok_at = utcnow()
                row.last_error = None
                if version:
                    row.version = version
            else:
                row.last_error = error[:512]
            await db.commit()

    # --- reads -----------------------------------------------------------------------------

    async def environment_views(self, access: InstanceAccess) -> list[EnvironmentView]:
        """Every environment of the instance; engine IDs of supported environments that are
        up (``docker/info`` failures leave it empty)."""
        async with self.client(access) as client:
            envs = await client.environments()
            views = []
            for env in envs:
                engine: str | None = None
                if env.supported and env.status == STATUS_UP:
                    try:
                        engine = await client.engine_of(env) or None
                    except PortainerError as err:
                        log.info("environment %d of %s skipped: %s", env.id, access.name, err.code)
                views.append(EnvironmentView(env, engine))
        return views

    async def edge_stack_file(self, instance_id: UUID, edge_stack_id: int, project: str) -> str:
        """The Compose file of an Edge Stack, which only Portainer has."""
        access = await self.access(instance_id)
        async with self.client(access) as client:
            return await client.edge_stack_file(edge_stack_id, project)

    async def stack_part(self, instance_id: UUID, portainer_stack_id: int) -> dict[str, Any]:
        """The Portainer part of a definition bundle (see :mod:`ferryway_central.definitions.
        bundle`). ``GitConfig`` credentials are gone already (parsed by the client)."""
        access = await self.access(instance_id)
        async with self.client(access) as client:
            stack = await client.stack(portainer_stack_id)
            content = await client.stack_file(portainer_stack_id)
        return {
            "stack_id": stack.id,
            "name": stack.name,
            "type": stack.type,
            "entry_point": stack.entry_point,
            "env": [{"name": n, "value": v} for n, v in stack.env],
            "additional_files": stack.additional_files,
            "git": stack.git.as_dict() if stack.git is not None else None,
            "file": content,
        }

    # --- matching --------------------------------------------------------------------------

    async def sync_all(self) -> None:
        async with self._lock:
            await self._sync_all()

    async def _sync_all(self) -> None:
        keys = self.runtime.keys
        if keys is None:
            return
        async with read_session(self.runtime.session_factory) as db:
            rows = list(await db.scalars(select(PortainerInstance)))
            accesses = [access_of(row, keys.db_secrets) for row in rows]
        found: dict[UUID, list[EnvironmentView]] = {}
        for access in accesses:
            try:
                async with self.client(access) as client:
                    version = await client.version()
                found[access.id] = await self.environment_views(access)
                await self._record(access.id, version, None)
            except PortainerError as err:
                log.warning("Portainer instance %s: %s", access.name, err)
                await self._record(access.id, None, str(err))
        found = await self._link_nodes(found)
        await self._match_stacks(found)

    async def _link_nodes(
        self, found: dict[UUID, list[EnvironmentView]]
    ) -> dict[UUID, list[EnvironmentView]]:
        """Link nodes to environments; returns ``found`` without the instances removed since
        they were read (a removal while Portainer was being called links nothing to them).

        ``portainer_match`` is None while no instance is registered (as after a removal, see
        :func:`ferryway_central.portainer.instances.unlink`), and for a node not compared yet;
        ``none`` means compared with the registered instances and not found."""
        unlinked: list[UUID] = []
        async with self.runtime.session_factory() as db:
            registered = set(await db.scalars(select(PortainerInstance.id)))
            found = {k: v for k, v in found.items() if k in registered}
            env_count: Counter[str] = Counter()
            where: dict[str, tuple[UUID, int]] = {}
            listed: dict[tuple[UUID, int], EnvironmentView] = {}
            for instance_id, views in found.items():
                for view in views:
                    listed[(instance_id, view.environment.id)] = view
                    if view.engine_id:
                        env_count[view.engine_id] += 1
                        where[view.engine_id] = (instance_id, view.environment.id)
            nodes = list(
                await db.scalars(
                    select(Node).where(
                        Node.deleted_at.is_(None), Node.status == NodeStatus.ACTIVE.value
                    )
                )
            )
            node_count = Counter(n.docker_engine_id for n in nodes if n.docker_engine_id)
            for node in nodes:
                engine = node.docker_engine_id
                linked = node.portainer_instance_id
                if linked is not None and linked not in found and linked in registered:
                    continue  # its instance was not reachable this time: keep the link
                if linked is not None and node.portainer_endpoint_id is not None:
                    current = listed.get((linked, node.portainer_endpoint_id))
                    if (
                        current is not None
                        and current.environment.supported
                        and current.engine_id is None
                        and (not engine or env_count[engine] == 0)
                    ):
                        continue  # environment down or docker/info failed: engine unknown
                before = (node.portainer_instance_id, node.portainer_endpoint_id)
                if not engine or env_count[engine] == 0:
                    node.portainer_match = PortainerMatch.NONE.value if registered else None
                    node.portainer_instance_id = None
                    node.portainer_endpoint_id = None
                elif env_count[engine] > 1 or node_count[engine] > 1:
                    node.portainer_match = PortainerMatch.DUPLICATE_ENGINE_ID.value
                    node.portainer_instance_id = None
                    node.portainer_endpoint_id = None
                else:
                    node.portainer_match = PortainerMatch.MATCHED.value
                    node.portainer_instance_id, node.portainer_endpoint_id = where[engine]
                if before[0] is not None and before != (
                    node.portainer_instance_id,
                    node.portainer_endpoint_id,
                ):
                    unlinked.append(node.id)
            reset: list[UUID] = []
            if unlinked:
                for stack in await db.scalars(
                    select(Stack).where(
                        Stack.node_id.in_(unlinked),
                        Stack.deleted_at.is_(None),
                        Stack.portainer_stack_id.is_not(None),
                    )
                ):
                    stack.kind = StackKind.COMPOSE.value
                    stack.portainer_instance_id = None
                    stack.portainer_stack_id = None
                    stack.definition_signature = None
                    reset.append(stack.id)
            await db.commit()
        await self._reread(reset)
        return found

    async def _match_stacks(self, found: dict[UUID, list[EnvironmentView]]) -> None:
        async with self.runtime.session_factory() as db:
            nodes = list(
                await db.scalars(
                    select(Node).where(
                        Node.deleted_at.is_(None),
                        Node.portainer_instance_id.is_not(None),
                        Node.portainer_endpoint_id.is_not(None),
                    )
                )
            )
            targets = [
                (n.id, n.portainer_instance_id, n.portainer_endpoint_id)
                for n in nodes
                if n.portainer_instance_id in found
            ]
        for node_id, instance_id, endpoint_id in targets:
            assert instance_id is not None and endpoint_id is not None
            try:
                access = await self.access(instance_id)
                async with self.client(access) as client:
                    stacks = await client.stacks(endpoint_id)
            except PortainerError as err:
                log.warning("stacks of environment %d not read: %s", endpoint_id, err)
                continue
            results = await self._apply_stacks(node_id, instance_id, endpoint_id, stacks, None)
            await self._reread([sid for sid, (_m, changed) in results.items() if changed])
            await elsewhere.check(self.runtime, node_id, stacks)
        await elsewhere.forget_nodes(self.runtime, {n.id for n in nodes})

    async def _apply_stacks(
        self,
        node_id: UUID,
        instance_id: UUID,
        endpoint_id: int,
        portainer_stacks: list[PortainerStack],
        only: UUID | None,
    ) -> dict[UUID, tuple[bool, bool]]:
        """Match the node's Compose stacks (or only ``only``) against ``portainer_stacks``;
        (matched, match changed) per stack."""
        candidates = {
            (s.name.lower(), s.project_path): s
            for s in portainer_stacks
            if s.type == STACK_TYPE_COMPOSE and s.endpoint_id == endpoint_id
        }
        result: dict[UUID, tuple[bool, bool]] = {}
        async with self.runtime.session_factory() as db:
            query = select(Stack).where(
                Stack.node_id == node_id,
                Stack.deleted_at.is_(None),
                Stack.kind.in_((StackKind.COMPOSE.value, StackKind.PORTAINER.value)),
            )
            if only is not None:
                query = query.where(Stack.id == only)
            stacks = list(await db.scalars(query))
            moving = await self._moving(db, [s.id for s in stacks])
            for stack in stacks:
                if stack.id in moving:
                    result[stack.id] = (stack.portainer_stack_id is not None, False)
                    continue
                comps = list(
                    await db.scalars(select(Component).where(Component.stack_id == stack.id))
                )
                wd = working_dir(comps)
                before = (stack.portainer_instance_id, stack.portainer_stack_id)
                if stack.status != StackStatus.PRESENT.value or not wd:
                    # A missing stack (or one with no container to read working_dir from)
                    # keeps its match until its containers are back.
                    result[stack.id] = (stack.portainer_stack_id is not None, False)
                    continue
                project = stack.key.split(":", 1)[1] if ":" in stack.key else stack.name
                match = candidates.get((project.lower(), wd))
                if match is not None:
                    stack.kind = StackKind.PORTAINER.value
                    stack.portainer_instance_id = instance_id
                    stack.portainer_stack_id = match.id
                else:
                    stack.kind = StackKind.COMPOSE.value
                    stack.portainer_instance_id = None
                    stack.portainer_stack_id = None
                changed = before != (stack.portainer_instance_id, stack.portainer_stack_id)
                if changed and only is None:
                    # The definition source changes: the next inventory, or the read
                    # requested below, reads it again.
                    stack.definition_signature = None
                result[stack.id] = (match is not None, changed)
            await db.commit()
        return result

    @staticmethod
    async def _moving(db: AsyncSession, stack_ids: list[UUID]) -> set[UUID]:
        """Stacks whose Portainer record a migration has on another environment than the
        stack's node, or may have: their match is not judged until it is put right."""
        return set(
            await db.scalars(
                select(StackMigration.stack_id).where(
                    StackMigration.stack_id.in_(stack_ids),
                    StackMigration.recreate_route == "portainer_move",
                    StackMigration.updates_state.in_(("suspended", "restore_pending")),
                )
            )
        )

    @staticmethod
    async def _stack_place(db: AsyncSession, stack_id: UUID) -> tuple[Stack, Node | None] | None:
        """The stack and its node, None instead of a node not linked to an environment; None
        when the stack is gone."""
        stack = await db.get(Stack, stack_id)
        if stack is None:
            return None
        node = await db.get(Node, stack.node_id)
        if node is None or node.portainer_instance_id is None or node.portainer_endpoint_id is None:
            return stack, None
        return stack, node

    async def _unlink_stack(self, stack_id: UUID) -> None:
        """The stack's node is not linked to Portainer (checked again in this transaction)."""
        async with self.runtime.session_factory() as db:
            found = await self._stack_place(db, stack_id)
            if found is None or found[1] is not None or found[0].portainer_stack_id is None:
                return
            stack = found[0]
            stack.kind = StackKind.COMPOSE.value
            stack.portainer_instance_id = None
            stack.portainer_stack_id = None
            await db.commit()

    async def match_stack(self, stack_id: UUID) -> bool:
        """Match one stack now (before its definition read). An unreachable Portainer keeps
        the earlier match."""
        # Read first: before every definition read, and most stacks have nothing to change.
        async with read_session(self.runtime.session_factory) as db:
            found = await self._stack_place(db, stack_id)
        if found is None:
            return False
        stack, node = found
        previously = stack.portainer_stack_id is not None
        if node is None:
            if previously:
                await self._unlink_stack(stack_id)
            return False
        assert node.portainer_instance_id is not None and node.portainer_endpoint_id is not None
        node_id = node.id
        instance_id, endpoint_id = node.portainer_instance_id, node.portainer_endpoint_id
        try:
            access = await self.access(instance_id)
            async with self.client(access) as client:
                stacks = await client.stacks(endpoint_id)
        except PortainerError as err:
            log.warning("Portainer stacks not read: %s", err)
            return previously
        matched = await self._apply_stacks(node_id, instance_id, endpoint_id, stacks, stack_id)
        return matched.get(stack_id, (False, False))[0]

    def reread_soon(self, stack_ids: list[UUID]) -> None:
        """:meth:`_reread` as a task (after a transaction that unlinked stacks)."""
        if stack_ids:
            self.spawn(self._reread(stack_ids))

    async def _reread(self, stack_ids: list[UUID]) -> None:
        """Request a definition read of stacks whose Portainer match changed."""
        ops = self.runtime.ops
        if ops is None:
            return
        for stack_id in stack_ids:
            try:
                await ops.request_definition_read(stack_id, SYSTEM)
            except OperationRefusedError as err:
                log.info("definition read of stack %s not requested: %s", stack_id, err.code)
