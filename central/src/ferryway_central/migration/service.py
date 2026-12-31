"""The migration of a stack to another node (docs/dev/phase2-design.md): checks, the four
stretches (pre-copy, switch, return, cleanup), the automatic rollback, sweeps, central restart
and the recovery hold.

Each stretch is a parent operation of the central (``migration.*``) holding its locks while it
runs; between stretches nothing is locked and the stack works on its current node. Like the
restore parent (stage 10), a stretch is a persisted step machine: :meth:`advance` reads the
row, the parent and the current child and takes one step at a time, after every child's final
state and on every sweep (2 s). The run's state bag is ``stack_migrations.result``.

After a central restart (design "Central restart"): checks end and must be run again; a
pre-copy, a return and a cleanup resume from their step (every step there is repeatable);
a switch before the stop fails with nothing changed, from the stop to the health check it
rolls back once its current child is final, and after the identity switch it closes.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ferryway_central import audit
from ferryway_central.backup import locks
from ferryway_central.backup import model as bm
from ferryway_central.backup.storage import StorageError
from ferryway_central.channel.protocol import clean_text
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Component,
    ComponentKind,
    DefinitionDrift,
    DefinitionVersion,
    Node,
    NodeInventory,
    NodeStatus,
    Operation,
    OperationStatus,
    PortainerInstance,
    PortainerMatch,
    Stack,
    StackKind,
    StackStatus,
)
from ferryway_central.db.models_destinations import GrantMode, Repository, RepositoryStatus
from ferryway_central.db.models_migration import FINAL_STATES, MigrationState, StackMigration
from ferryway_central.db.models_operations import (
    LIVE_COPY_STATES,
    BackupCopy,
    CopyKind,
    CopyStatus,
    LockMode,
    LockResource,
    OperationLog,
    OperationStep,
    StepState,
)
from ferryway_central.db.models_restore import ClaimKind, StackKeyClaim, StackNodeHistory
from ferryway_central.definitions import bundle as bundles
from ferryway_central.inventory.plain import plain
from ferryway_central.migration import arrival, back, guard, images, left, move, routes, specs
from ferryway_central.migration import checks as ck
from ferryway_central.migration import copies as mc
from ferryway_central.migration import model as m
from ferryway_central.migration import plan as mp
from ferryway_central.migration.alerting import MigrationRef
from ferryway_central.nodes import address
from ferryway_central.portainer import updates
from ferryway_central.portainer.client import NO_ANSWER, version_supported
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.recovery import hold
from ferryway_central.restores import model as rm
from ferryway_central.restores import plan as rplan
from ferryway_central.restores.children import (
    ACTIVE,
    FINAL,
    IN_FLIGHT,
    ChildLifecycle,
    failure_code,
)
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

log = logging.getLogger(__name__)
SYSTEM = audit.SYSTEM
SWEEP_EVERY = timedelta(seconds=2)
CHECKS_QUIET = timedelta(seconds=30)
"""Checks with nothing pending on a node and no news for this long were cut short by an error of
the central (:meth:`MigrationService._restart_checks`); doubled each time, up to ten minutes."""
CHECKS_QUIET_MAX = timedelta(minutes=10)
OUTCOME_RETRY = timedelta(seconds=5)
S = MigrationState
SPECS_WAITING = 64
"""Most source checks whose network settings wait to be sealed (late results leave theirs)."""
_BACKUP_OPEN = ("pending", "sent", "running", "unknown")
_DESTINATION_CHANGE = "destination.change"
_STRETCH_STATE = {
    m.TYPE_PRECOPY: S.PRECOPYING.value,
    m.TYPE_SWITCH: S.SWITCHING.value,
    m.TYPE_RETURN: S.RETURNING.value,
    m.TYPE_CLEANUP: S.CLEANING.value,
}
_FORWARD = frozenset({"stop", "final_copy", "data", "address_probe", "recreate", "health"})
"""Switch steps after which a central restart rolls back (design "Central restart")."""
_CHECK_FACTS = {
    m.TYPE_SOURCE_CHECK: "source",
    m.TYPE_CHECK: "arrival",
    rm.TYPE_STACK_CHECK: "stack",
}
"""The checks of phase A, in the order they run, and where their facts are kept."""
_RECREATE_NOTHING = rm.RECREATE_NOTHING_CODES


Confirm = Callable[..., Awaitable[None]]
"""``confirm(db, row, **detail)`` of an accepted request: spends its step-up code, when it has
one, and writes the audit row with the user, the name and the address (api/migrations.py)."""


class MigrationRefusedError(StackError):
    """A request that cannot be accepted; ``code`` and ``status`` for the API."""


class _ClosingError(Exception):
    """The central is stopping: a wait ends without a change."""


def _uuid(text: Any) -> UUID | None:
    try:
        return UUID(str(text))
    except ValueError:
        return None


def _ports(desc: dict[str, Any]) -> list[dict[str, Any]]:
    """Published host ports of the definition, with their host address."""
    out: set[tuple[str, int, str]] = set()
    for c in desc["containers"]:
        bindings = ((c.get("HostConfig") or {}).get("PortBindings")) or {}
        if not isinstance(bindings, dict):
            continue
        for key, values in bindings.items():
            proto = str(key).split("/")[1] if "/" in str(key) else "tcp"
            for b in values or []:
                port = str((b or {}).get("HostPort") or "")
                if port.isdigit():
                    out.add((str((b or {}).get("HostIp") or ""), int(port), proto))
    return [{"host_ip": h, "port": p, "protocol": pr} for h, p, pr in sorted(out)]


class MigrationService(ChildLifecycle):
    child_types = m.CHILD_TYPES
    owned_by_migration = True

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.progress: dict[UUID, dict[str, Any]] = {}
        self._child_ids: set[UUID] = set()
        self._resynced: dict[UUID, UUID] = {}
        self._log_last: dict[UUID, int] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._locks: dict[UUID, asyncio.Lock] = {}
        self._closing = False
        self._sweeping: asyncio.Future[None] | None = None
        self._sweep_lock = asyncio.Lock()
        self._after_final: set[UUID] = set()
        self._repo_ids: dict[UUID, UUID | None] = {}
        self._last_purge: datetime | None = None
        self._checks_restarted: dict[UUID, int] = {}
        self._network_specs: dict[UUID, dict[str, bytes]] = {}
        """Of a ``migration.source.check`` between its result and :meth:`_check_done`, which
        seals them; a restart in between runs the checks again (:meth:`recover`)."""
        self._since = time.monotonic()

    # --- tasks ----------------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        if self._closing:
            coro.close()
            return asyncio.ensure_future(asyncio.sleep(0))

        async def guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except _ClosingError:
                return
            except Exception:
                log.exception("migration task failed")

        task = asyncio.ensure_future(guard())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def idle(self, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._tasks and loop.time() < deadline:
            await asyncio.wait(set(self._tasks), timeout=0.05)

    async def close(self) -> None:
        self._closing = True
        sweeping = self._sweeping
        if sweeping is not None:
            await asyncio.wait({sweeping}, timeout=10.0)
            if not sweeping.done():
                sweeping.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sweeping
        await self.idle(10.0)
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def run(self, every: timedelta = SWEEP_EVERY) -> None:
        while not self._closing:
            await asyncio.sleep(every.total_seconds())
            if self._closing:
                return
            self._sweeping = asyncio.ensure_future(self.sweep())
            try:
                await asyncio.shield(self._sweeping)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("migration sweep failed")
            finally:
                if self._sweeping.done():
                    self._sweeping = None

    # --- helpers --------------------------------------------------------------------------

    def _connected(self, node_id: UUID | None) -> bool:
        return node_id is not None and self.runtime.channels.get(node_id) is not None

    def _lost(self, node: Node | None, after: timedelta) -> bool:
        """The node is revoked, deleted, or was last connected more than ``after`` ago; an
        absence counts only once this central has been up long enough for it to connect."""
        if node is None or node.deleted_at is not None or node.status != NodeStatus.ACTIVE.value:
            return True
        if self._connected(node.id) or time.monotonic() - self._since < (
            m.CENTRAL_UP.total_seconds()
        ):
            return False
        return node.last_seen_at is None or utcnow() - node.last_seen_at > after

    @staticmethod
    def _patient(waiting: str) -> dict[str, Any]:
        """Parameters of the start that ends a rollback or a way back: the stack is down
        everywhere, so it waits for its node (alert ``waiting`` after the delivery time)."""
        return {
            "queue_deadline": (utcnow() + m.PATIENT_START).isoformat(),
            "waiting_alert": waiting,
        }

    def _configuration_changed(self) -> None:
        """The catalog copy follows (stage 11)."""
        if self.runtime.catalog is not None:
            with contextlib.suppress(Exception):
                self.runtime.catalog.notify_config_change()

    def grant_mode(self, op: Operation) -> GrantMode | None:
        if op.type in m.WRITING_TYPES:
            return GrantMode.WRITE
        if op.type in m.READING_TYPES:
            return GrantMode.READ
        return None

    async def _bundle(self, db: AsyncSession, stack_id: UUID) -> dict[str, Any] | None:
        """The stack's latest definition, decrypted in memory (never logged or returned)."""
        keys = self.runtime.keys
        row = await bundles.latest(db, stack_id)
        if row is None or keys is None:
            return None
        try:
            return bundles.decrypt(keys, row)
        except Exception:
            log.warning("definition of stack %s could not be decrypted", stack_id)
            return None

    async def _version_bundle(
        self, db: AsyncSession, version_id: UUID | None
    ) -> dict[str, Any] | None:
        keys = self.runtime.keys
        row = await db.get(DefinitionVersion, version_id) if version_id else None
        if row is None or keys is None:
            return None
        try:
            return bundles.decrypt(keys, row)
        except Exception:
            return None

    async def _inventory(self, db: AsyncSession, node_id: UUID) -> dict[str, Any]:
        row = await db.scalar(select(NodeInventory).where(NodeInventory.node_id == node_id))
        return dict(row.content) if row is not None else {}

    async def _wait_op(self, op_id: UUID, timeout: timedelta) -> str | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout.total_seconds()
        while loop.time() < deadline:
            if self._closing:
                raise _ClosingError
            async with self.runtime.session_factory() as db:
                status = await db.scalar(select(Operation.status).where(Operation.id == op_id))
            if status is None or status not in bm.OPEN:
                return str(status) if status is not None else None
            await asyncio.sleep(0.1)
        return None

    async def _read_definition(self, stack_id: UUID) -> None:
        """Read the definition on the stack's node now; without an answer the latest stays."""
        ops = self.runtime.ops
        if ops is not None:
            with contextlib.suppress(Exception):
                read_id, _ = await ops.request_definition_read(stack_id, SYSTEM)
                await self._wait_op(read_id, m.INVENTORY_FRESH)

    def stop_if_closing(self) -> None:
        if self._closing:
            raise _ClosingError

    async def _fresh_inventory(self, node_id: UUID, wait: timedelta = m.INVENTORY_FRESH) -> bool:
        ops = self.runtime.ops
        if ops is None or not self._connected(node_id):
            return False
        try:
            op_id = await ops.request_inventory(node_id, SYSTEM)
        except Exception:
            return False
        return await self._wait_op(op_id, wait) == OperationStatus.SUCCEEDED.value

    async def _ref(
        self, db: AsyncSession, mig: StackMigration, node_id: UUID | None
    ) -> MigrationRef:
        stack = await db.get(Stack, mig.stack_id)
        node = await db.get(Node, node_id) if node_id else None
        origin = await db.get(Node, mig.origin_node_id)
        target = await db.get(Node, mig.target_node_id)
        return MigrationRef(
            migration_id=mig.id,
            stack_id=mig.stack_id,
            stack_name=stack.name if stack else None,
            node_id=node_id,
            node_name=node.name if node else None,
            operation_id=_uuid((mig.result or {}).get("stretch"))
            if (mig.result or {}).get("stretch")
            else None,
            from_node=origin.name if origin else None,
            to_node=target.name if target else None,
        )

    async def _patch(self, mid: UUID, **values: Any) -> None:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                return
            mig.result = {**(mig.result or {}), **values}
            await db.commit()

    async def _set_step(
        self, db: AsyncSession, op_id: UUID, name: str, state: StepState, message: str | None = None
    ) -> None:
        step = await db.scalar(
            select(OperationStep).where(
                OperationStep.operation_id == op_id, OperationStep.name == name
            )
        )
        if step is None:
            return
        now = utcnow()
        if state == StepState.RUNNING:
            step.started_at = step.started_at or now
        elif state != StepState.PENDING:
            step.started_at = step.started_at or now
            step.finished_at = now
        step.state = state.value
        if message is not None:
            step.message = clean_text(message, 512) or None

    async def _goto(
        self, db: AsyncSession, mig: StackMigration, step: str, *, done: str | None = None
    ) -> None:
        stretch = _uuid((mig.result or {}).get("stretch"))
        if stretch is not None:
            if done:
                await self._set_step(db, stretch, done, StepState.DONE)
            await self._set_step(db, stretch, step, StepState.RUNNING)
        mig.step = step
        mig.updated_at = utcnow()

    async def _go(self, mid: UUID, step: str, *, done: str | None = None, **bag: Any) -> bool:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            await self._goto(db, mig, step, done=done)
            mig.result = {**(mig.result or {}), "queue": None, "head": None, **bag}
            await db.commit()
        return True

    async def _audit(
        self, db: AsyncSession, action: str, mig: StackMigration, actor: str = SYSTEM, **detail: Any
    ) -> None:
        await audit.record(
            db,
            action=action,
            actor=actor,
            target=f"stack:{mig.stack_id}",
            detail={"migration": str(mig.id), **{k: v for k, v in detail.items() if v is not None}},
        )

    async def _repo_id(self, stack_id: UUID) -> UUID | None:
        """The stack's repository (stage 5), asked outside any transaction (the storage may
        open its own) and remembered for :meth:`_repository`."""
        try:
            ref = await self.runtime.backup_storage.repository_for(stack_id)
        except StorageError:
            self._repo_ids[stack_id] = None
            return None
        found: UUID = ref.id
        self._repo_ids[stack_id] = found
        return found

    async def _repository(self, db: AsyncSession, stack_id: UUID) -> Repository | None:
        repo_id = self._repo_ids.get(stack_id)
        return await db.get(Repository, repo_id) if repo_id is not None else None

    async def _stack_of(self, mid: UUID) -> UUID | None:
        async with self.runtime.session_factory() as db:
            stack_id: UUID | None = await db.scalar(
                select(StackMigration.stack_id).where(StackMigration.id == mid)
            )
        if stack_id is not None:
            await self._repo_id(stack_id)
        return stack_id

    # --- targets, plan and checks ---------------------------------------------------------

    def _too_old(self, node: Node) -> bool:
        return not set(node.agent_operation_types or []) >= m.AGENT_TYPES

    async def _node_problem(self, db: AsyncSession, node: Node | None) -> str | None:
        if node is None or node.deleted_at is not None:
            return "revoked"
        if node.status != NodeStatus.ACTIVE.value:
            return "revoked"
        if not self._connected(node.id):
            return "unreachable"
        return None

    @staticmethod
    def _portainer_down(inst: PortainerInstance | None) -> bool:
        """The instance never answered."""
        return inst is None or bool(inst.last_error and inst.last_ok_at is None)

    async def _migratable(self, db: AsyncSession, stack: Stack | None) -> str | None:
        if (
            stack is None
            or stack.deleted_at is not None
            or stack.status != StackStatus.PRESENT.value
        ):
            return "missing"
        if await bundles.latest(db, stack.id) is None:
            return "no_definition"
        if stack.portainer_instance_id is not None and self._portainer_down(
            await db.get(PortainerInstance, stack.portainer_instance_id)
        ):
            return "portainer_down"
        if await db.scalar(
            select(StackMigration.id).where(
                StackMigration.stack_id == stack.id, StackMigration.state.notin_(FINAL_STATES)
            )
        ):
            return "migration_open"
        return None

    @staticmethod
    def _in_instance(node: Node | None, instance: UUID | None, stack: Stack | None) -> bool:
        """The node is an environment of ``instance``, the Portainer that has the stack."""
        return (
            node is not None
            and stack is not None
            and instance is not None
            and node.portainer_match == PortainerMatch.MATCHED.value
            and node.portainer_instance_id == instance
            and stack.portainer_instance_id == instance
        )

    async def targets(self, stack_id: UUID) -> dict[str, Any]:
        async with read_session(self.runtime.session_factory) as db:
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.deleted_at is not None:
                raise MigrationRefusedError("stack not found", code="not_found", status=404)
            reason = await self._migratable(db, stack)
            origin = await db.get(Node, stack.node_id)
            bundle = await self._bundle(db, stack.id)
            out = []
            for node in await db.scalars(
                select(Node)
                .where(Node.deleted_at.is_(None), Node.id != stack.node_id)
                .order_by(Node.name)
            ):
                inst = (
                    await db.get(PortainerInstance, node.portainer_instance_id)
                    if node.portainer_instance_id
                    and node.portainer_match == PortainerMatch.MATCHED.value
                    else None
                )
                route = routes.choose(
                    bundle,
                    stack.kind,
                    old_in_portainer=stack.portainer_stack_id is not None,
                    arrival=inst.id if inst is not None else None,
                    same_portainer=inst is not None and self._in_instance(origin, inst.id, stack),
                    checked_version=inst is not None and version_supported(inst.version or ""),
                    name=stack.key.split(":", 1)[-1],
                ).route
                why: str | None = None
                if node.status != NodeStatus.ACTIVE.value:
                    why = "revoked"
                elif not self._connected(node.id):
                    why = "not_connected"
                elif route in routes.IN_PORTAINER and self._portainer_down(inst):
                    why = "portainer_down"
                elif self._too_old(node):
                    why = "agent_too_old"
                elif (
                    origin is not None
                    and origin.architecture
                    and node.architecture
                    and (origin.architecture != node.architecture)
                ):
                    why = "architecture"
                out.append(
                    {
                        "node_id": str(node.id),
                        "name": node.name,
                        "connected": self._connected(node.id),
                        "portainer": {
                            "instance_id": str(inst.id),
                            "environment_name": inst.name,
                        }
                        if inst is not None
                        else None,
                        "architecture": node.architecture,
                        "agent_version": node.agent_version,
                        "eligible": why is None,
                        "reason": why,
                        "route": route if route in routes.IN_PORTAINER else "agent",
                    }
                )
            del bundle
        return {"migratable": {"ok": reason is None, "reason": reason}, "targets": out}

    async def create(
        self,
        stack_id: UUID,
        target_node_id: UUID,
        user: str,
        *,
        retry_of: UUID | None = None,
        choices: dict[str, Any] | None = None,
        confirm: Confirm | None = None,
    ) -> UUID:
        await self._know_content(stack_id)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            if await self.runtime.recovery_hold.held(db):
                raise MigrationRefusedError(hold.MESSAGE, code="recovery_hold")
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.deleted_at is not None:
                raise MigrationRefusedError("stack not found", code="not_found", status=404)
            reason = await self._migratable(db, stack)
            if reason == "migration_open":
                raise MigrationRefusedError(
                    "a migration of this stack is open", code="migration_open"
                )
            if reason is not None:
                raise MigrationRefusedError(
                    f"this stack cannot be migrated ({reason})", code="stack_not_migratable"
                )
            target = await db.get(Node, target_node_id)
            problem = await self._node_problem(db, target) if target is not None else "revoked"
            if target is None or target.id == stack.node_id or problem or self._too_old(target):
                raise MigrationRefusedError(
                    "the arrival node cannot take this stack", code="target_not_eligible"
                )
            comps = list(await db.scalars(select(Component).where(Component.stack_id == stack.id)))
            items, _system, _network = mp.items_of(comps)
            mig = StackMigration(
                state=S.CHECKING.value,
                stack_id=stack.id,
                origin_node_id=stack.node_id,
                target_node_id=target.id,
                created_by=user,
                created_at=now,
                updated_at=now,
                expires_at=now + m.CHECKS_EXPIRE,
                items=items,
                choices=choices or {"accepted": [], "macvlan_parents": {}},
                expected_key=stack.key,
                generation=0,
                retry_of=retry_of,
                origin_portainer_stack_id=stack.portainer_stack_id,
                origin_portainer_instance_id=stack.portainer_instance_id,
                result={"after_checks": S.READY.value},
            )
            db.add(mig)
            try:
                await db.flush()
            except IntegrityError:
                raise MigrationRefusedError(
                    "a migration of this stack is open", code="migration_open"
                ) from None
            if confirm is not None:
                await confirm(db, mig, to_node=str(target.id))
            mid = mig.id
            await db.commit()
        await self._start_checks(mid)
        return mid

    async def _know_content(self, stack_id: UUID) -> None:
        """A stack that has just changed node has no known container, volume or folder until the
        inventory of the node it is on now (``_move_identity``): checks started then would look
        at nothing and find nothing wrong. That inventory is asked for here."""
        for asked in (False, True):
            async with self.runtime.session_factory() as db:
                stack = await db.get(Stack, stack_id)
                if stack is None or await self._migratable(db, stack) is not None:
                    return  # refused by the caller, with its reason
                node_id = stack.node_id
                if await db.scalar(
                    select(Component.id)
                    .where(
                        Component.stack_id == stack_id,
                        Component.kind == ComponentKind.CONTAINER.value,
                        Component.present.is_(True),
                    )
                    .limit(1)
                ):
                    return
            if asked or not await self._fresh_inventory(node_id, m.REQUEST_INVENTORY):
                raise MigrationRefusedError(
                    "the stack's node did not say what the stack has", code="origin_unreachable"
                )

    async def update_choices(
        self,
        mid: UUID,
        *,
        accepted: list[str] | None,
        parents: dict[str, str] | None,
        confirm: Confirm | None = None,
    ) -> None:
        rerun = False
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if mig.state not in (S.READY.value, S.PRECOPIED.value, S.ROLLED_BACK.value):
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            choices = dict(mig.choices or {})
            if accepted is not None:
                yellow = {
                    ck.row_id(r)
                    for r in (mig.preflight or {}).get("checks") or []
                    if r["level"] == ck.YELLOW
                }
                choices["accepted"] = sorted(set(accepted) & yellow)
            if parents is not None:
                clean = {
                    str(k)[:128]: str(v)[:32]
                    for k, v in parents.items()
                    if isinstance(v, str) and v and len(parents) <= 64
                }
                rerun = clean != (choices.get("macvlan_parents") or {})
                choices["macvlan_parents"] = clean
            if confirm is not None and choices != (mig.choices or {}):
                await confirm(
                    db,
                    mig,
                    accepted=choices.get("accepted") or [],
                    macvlan_parents=choices.get("macvlan_parents") or {},
                )
            mig.choices = choices
            mig.updated_at = utcnow()
            await db.commit()
        if rerun:
            await self.request_checks(mid)

    async def request_checks(self, mid: UUID, confirm: Confirm | None = None) -> None:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if mig.state not in (S.READY.value, S.PRECOPIED.value, S.ROLLED_BACK.value):
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            mig.result = {**(mig.result or {}), "after_checks": mig.state}
            mig.state = S.CHECKING.value if mig.state == S.READY.value else S.SWITCH_CHECKING.value
            mig.updated_at = utcnow()
            if confirm is not None:
                await confirm(db, mig)
            await db.commit()
        await self._start_checks(mid)

    async def _start_checks(self, mid: UUID) -> None:
        """Phase A: ``migration.source.check`` on the old node, then ``migration.check`` on the
        arrival node (its parameters come from the first: network settings, sizes)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            mig.generation = (mig.generation or 0) + 1
            pre = dict(mig.preflight or {})
            pre["pending"] = True
            pre["facts"] = {}
            pre["children"] = {}
            mig.preflight = pre
            stack = await db.get(Stack, mig.stack_id)
            assert stack is not None
            mig.items = await guard.items_now(db, mig)
            volumes = [i["source"] for i in mig.items if i["kind"] == "volume"]
            binds = [i["source"] for i in mig.items if i["kind"] == "bind"]
            op = await self.create_child(
                db,
                type_=m.TYPE_SOURCE_CHECK,
                node_id=mig.origin_node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=SYSTEM,
                params={
                    "generation": mig.generation,
                    "stack_key": stack.key,
                    "volumes": volumes,
                    "binds": binds,
                    "timeout_s": int(m.TIMEOUTS[m.TYPE_SOURCE_CHECK].total_seconds()),
                },
                now=now,
                migration_id=mig.id,
            )
            pre["children"] = {"source": str(op.id)}
            mig.preflight = pre
            op_id = op.id
            await db.commit()
        ops = self.runtime.ops
        if ops is not None:
            for node_id in (mig.origin_node_id, mig.target_node_id):
                with contextlib.suppress(Exception):
                    await ops.request_inventory(node_id, SYSTEM)
        self.kick_child(op_id)

    async def _check_done(self, mid: UUID, op: Operation) -> None:
        networks = self._network_specs.pop(op.id, None)
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None or mig.state not in (S.CHECKING.value, S.SWITCH_CHECKING.value):
                return
            if int((op.params or {}).get("generation") or -1) != mig.generation:
                return  # a late result of an earlier run of the checks
            pre = dict(mig.preflight or {})
            facts = dict(pre.get("facts") or {})
            res = op.result or {}
            ok = op.status == OperationStatus.SUCCEEDED.value
            key = _CHECK_FACTS[op.type]
            keys = self.runtime.keys
            lost = key == "source" and ok and (networks is None or keys is None)
            if key == "source" and ok and not lost:
                specs.store(keys, mig, networks or {})
            if lost:
                ok = False
                facts[key] = {"failure": "central_restarted"}
            elif key == "stack":
                code = "none" if ok else failure_code(res)
                facts[key] = {"failure": code}
                if not ok:
                    log.info("migration %s: stack check on the new node: %s", mid, code)
            elif ok:
                facts[key] = self._safe_facts(res)
            else:
                code = (
                    failure_code(res) if res.get("from_agent") else (op.failure_reason or "failed")
                )
                facts[key] = {"failure": code}
                if code == "agent_outdated":
                    facts.setdefault("agent_too_old", []).append(str(op.node_id))
            pre["facts"] = facts
            mig.preflight = pre
            await db.commit()
        if key == "source" and ok:
            await self._arrival_check(mid)
        elif not (key == "arrival" and ok and await self._stack_check(mid)):
            await self.evaluate(mid, int((op.params or {}).get("generation") or -1))

    async def _stack_check(self, mid: UUID) -> bool:
        """``restore.stack.check`` on the arrival node, on the agent route: what the recreate
        (C4) will refuse, asked while the stack still runs (design, checks table, ``recreate``).
        It reads the definition from a copy's metadata snapshot, so it needs a copy of the
        current version. False when there is none (before the first pre-copy of a stack never
        copied) or on the Portainer route: nothing was sent.

        Before the pre-copy it can stop at an image the node does not have yet; only
        ``unsafe_setting`` and ``stack_exists`` become rows, every other answer is one the
        other checks report or the pre-copy provides for. The checks after the pre-copy run
        it again with everything in place."""
        await self._stack_of(mid)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None or mig.state not in (S.CHECKING.value, S.SWITCH_CHECKING.value):
                return False
            repo = await self._repository(db, mig.stack_id)
            version = await bundles.latest(db, mig.stack_id)
            if repo is None or repo.status != RepositoryStatus.READY.value or version is None:
                return False
            choice = await self._choose_route(db, mig)
            source = choice.route
            if routes.agent_starts(choice.route, choice.reason):
                source = routes.AGENT_DESCRIPTION
            if source in routes.IN_PORTAINER:
                return False
            snapshot = await db.scalar(
                select(BackupCopy.meta_snapshot_id)
                .where(
                    BackupCopy.stack_id == mig.stack_id,
                    BackupCopy.repository_id == repo.id,
                    BackupCopy.status == CopyStatus.OK.value,
                    BackupCopy.meta_snapshot_id.is_not(None),
                    BackupCopy.definition_version_id == version.id,
                )
                .order_by(BackupCopy.created_at.desc())
                .limit(1)
            )
            if not snapshot:
                return False
            op = await self.create_child(
                db,
                type_=rm.TYPE_STACK_CHECK,
                node_id=mig.target_node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=SYSTEM,
                params={
                    "generation": mig.generation,
                    "repository_id": str(repo.id),
                    "meta_snapshot_id": snapshot,
                    "source": source,
                    "pull": False,
                },
                now=now,
                migration_id=mig.id,
            )
            pre = dict(mig.preflight or {})
            pre["children"] = {**(pre.get("children") or {}), "stack": str(op.id)}
            mig.preflight = pre
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return True

    def _safe_facts(self, res: dict[str, Any]) -> dict[str, Any]:
        """The stored part of a check result: names, paths, ports, sizes, interfaces."""
        out = {k: v for k, v in res.items() if k not in ("detail", "outcome", "from_agent")}
        return {**out, "networks": res.get("networks") or []}

    async def _arrival_check(self, mid: UUID) -> None:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            source = ((mig.preflight or {}).get("facts") or {}).get("source") or {}
            fixed = source.get("fixed_addresses") or []
            sizes = {
                str(i.get("reference")): int(i.get("size_bytes") or 0)
                for i in source.get("images") or []
            }
            items = mp.with_sizes(mig.items, source)
            mig.items = items
            comps = list(
                await db.scalars(select(Component).where(Component.stack_id == mig.stack_id))
            )
            _items, system, _network = mp.items_of(comps)
            earlier = await arrival.attempts(db, mig)
            own_paths = {
                *mp.ledger_names(mig.arrival_objects, "bind"),
                *arrival.filled(earlier, "bind"),
            }
            # From the Docker description the agent makes containers only: no Compose there to
            # make the project's own networks.
            choice = await self._choose_route(db, mig)
            all_networks = routes.described(choice.route, choice.reason)
            nets = []
            for n in source.get("networks") or []:
                spec = n.get("spec") or {}
                driver = str(spec.get("driver") or "")
                if not (n.get("external") or all_networks or driver in ("macvlan", "ipvlan")):
                    continue
                name = str(spec.get("name") or "")
                nets.append(
                    {
                        "name": name,
                        "external": bool(n.get("external")),
                        "fixed_ipv4": [
                            str(a["ipv4"])
                            for a in fixed
                            if a.get("network") == name and a.get("ipv4")
                        ],
                        "fixed_ipv6": [
                            str(a["ipv6"])
                            for a in fixed
                            if a.get("network") == name and a.get("ipv6")
                        ],
                    }
                )
            params = {
                "generation": mig.generation,
                "networks": nets,
                "binds": sorted({*(i["target"] for i in items if i["kind"] == "bind"), *system}),
                "image_refs": sorted(sizes),
                "space": mp.space_items(items, sizes, sorted(sizes)),
                "own_migration_ids": [str(mig.id), *(str(e.id) for e in earlier)],
                "own_paths": sorted(own_paths),
                "timeout_s": int(m.TIMEOUTS[m.TYPE_CHECK].total_seconds()),
            }
            op = await self.create_child(
                db,
                type_=m.TYPE_CHECK,
                node_id=mig.target_node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=SYSTEM,
                params=params,
                now=now,
                migration_id=mig.id,
            )
            pre = dict(mig.preflight or {})
            pre["children"] = {**(pre.get("children") or {}), "arrival": str(op.id)}
            mig.preflight = pre
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)

    async def _choose_route(self, db: AsyncSession, mig: StackMigration) -> routes.Choice:
        stack = await db.get(Stack, mig.stack_id)
        target = await db.get(Node, mig.target_node_id)
        origin = await db.get(Node, mig.origin_node_id)
        matched = target is not None and target.portainer_match == PortainerMatch.MATCHED.value
        arrival_in = target.portainer_instance_id if target is not None and matched else None
        inst = await db.get(PortainerInstance, arrival_in) if arrival_in else None
        return routes.choose(
            await self._bundle(db, mig.stack_id),
            stack.kind if stack else "compose",
            old_in_portainer=mig.origin_portainer_stack_id is not None,
            arrival=arrival_in,
            same_portainer=mig.origin_portainer_instance_id == arrival_in
            and self._in_instance(origin, arrival_in, stack),
            checked_version=inst is not None and version_supported(inst.version or ""),
            name=(mig.expected_key or "").split(":", 1)[-1],
            from_registry=self._from_registry(mig),
        )

    @staticmethod
    def _from_registry(mig: StackMigration) -> bool:
        return (mig.choices or {}).get("images_from") == routes.REGISTRY

    async def _route(self, mid: UUID) -> dict[str, Any]:
        """The recreate route (:mod:`~ferryway_central.migration.routes`), what Portainer says
        of the old stack, and whether a stack of that name exists on the arrival environment.
        Portainer is asked outside any transaction, and only when this migration needs it."""
        from ferryway_central.portainer.client import PortainerError

        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                return {}
            target = await db.get(Node, mig.target_node_id)
            origin = await db.get(Node, mig.origin_node_id)
            matched = target is not None and target.portainer_match == PortainerMatch.MATCHED.value
            choice = await self._choose_route(db, mig)
            old_id = mig.origin_portainer_stack_id
            if await arrival.other_instance(
                db, mig.origin_node_id, mig.origin_portainer_instance_id
            ):
                old_id = None  # nothing is asked of the Portainer that manages the node now
            old = await self._portainer_of(db, mig.origin_node_id) if old_id else None
            found = (
                await self._portainer_of(db, mig.target_node_id)
                if choice.route in routes.IN_PORTAINER
                else None
            )
            project = (mig.expected_key or "").split(":", 1)[-1]
            names = (origin.name if origin else "origin", target.name if target else "arrival")
        out: dict[str, Any] = {
            "route": choice.route,
            "route_reason": choice.reason,
            "arrival_docker": not matched,
            "old_in_portainer": mig.origin_portainer_stack_id is not None,
        }
        down: list[str] = []
        if old_id is not None:
            try:
                if old is None or self.runtime.portainer is None:
                    raise PortainerError("no Portainer on this node", code="unreachable")
                access, endpoint = old
                async with self.runtime.portainer.client(access) as client:
                    record = await client.stack(old_id)
                if record.endpoint_id != endpoint or not arrival.same_name(record.name, project):
                    out["portainer_changed"] = True
                out["lost"] = routes.lost(record)
            except PortainerError as err:
                if err.code != "not_found":
                    down.append(names[0])
                elif choice.route == routes.PORTAINER_MOVE:
                    out["portainer_changed"] = True
        if choice.route in routes.IN_PORTAINER:
            try:
                if found is None or self.runtime.portainer is None:
                    raise PortainerError("no Portainer on this node", code="unreachable")
                access, endpoint = found
                async with self.runtime.portainer.client(access) as client:
                    if any(
                        arrival.same_name(st.name, choice.name or "")
                        for st in await client.stacks(endpoint)
                    ):
                        out["portainer_taken"] = choice.name
            except PortainerError:
                down.append(names[1])
        out["portainer_down"] = down
        return out

    async def _facts(
        self, db: AsyncSession, mig: StackMigration, extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        facts = dict((mig.preflight or {}).get("facts") or {})
        stack = await db.get(Stack, mig.stack_id)
        origin = await db.get(Node, mig.origin_node_id)
        target = await db.get(Node, mig.target_node_id)
        f: dict[str, Any] = {
            "source": facts.get("source"),
            "arrival": facts.get("arrival"),
            "held": await self.runtime.recovery_hold.held(db),
            "choices": mig.choices or {},
        }
        nodes: list[tuple[str, str]] = []
        for role, node in (("origin", origin), ("arrival", target)):
            problem = await self._node_problem(db, node)
            if problem:
                nodes.append((problem, node.name if node else role))
        if mig.origin_node_id == mig.target_node_id:
            nodes.append(("same_node", target.name if target else "arrival"))
        nodes += [("portainer_down", name) for name in (extra or {}).get("portainer_down") or []]
        f["nodes"] = nodes
        f["agent_too_old"] = sorted(
            {n.name for n in (origin, target) if n is not None and self._too_old(n)}
            | {
                n.name
                for n in (origin, target)
                if n is not None and str(n.id) in (facts.get("agent_too_old") or [])
            }
        )
        busy: list[str] = []
        if await db.scalar(
            select(Operation.id).where(
                Operation.stack_id == mig.stack_id,
                Operation.type == "restore",
                Operation.status.in_(_BACKUP_OPEN),
            )
        ):
            busy.append("restore_open")
        if await db.scalar(
            select(Operation.id).where(
                Operation.stack_id == mig.stack_id,
                Operation.type == bm.TYPE_BACKUP,
                Operation.status == OperationStatus.UNKNOWN.value,
            )
        ):
            busy.append("backup_unknown")
        if await db.scalar(
            select(Operation.id).where(
                Operation.stack_id == mig.stack_id,
                Operation.type == _DESTINATION_CHANGE,
                Operation.status.in_(bm.ACTIVE),
            )
        ):
            busy.append("destination_change")
        f["busy"] = busy
        f["backup_waiting"] = bool(
            await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == mig.stack_id,
                    Operation.type == bm.TYPE_BACKUP,
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.parent_id.is_(None),
                )
            )
        )
        comps = list(await db.scalars(select(Component).where(Component.stack_id == mig.stack_id)))
        containers = [c for c in comps if c.kind == ComponentKind.CONTAINER.value and c.present]
        f["running"] = any((c.summary or {}).get("state") == "running" for c in containers)
        repo = await self._repository(db, mig.stack_id)
        if repo is None:
            f["repository"] = "none"
        elif repo.status == RepositoryStatus.MISSING.value and repo.restic_id is None:
            # Never created (no copy yet): the pre-copy's first copy creates it, as a backup
            # does (specification: "if there is no recent backup, it makes a new one").
            f["repository"] = "ready"
        elif repo.status == RepositoryStatus.CHECK_FAILED.value:
            f["repository"] = "check_failed"
        elif repo.status in (
            RepositoryStatus.MISSING.value,
            RepositoryStatus.PASSWORD_MISMATCH.value,
        ):
            f["repository"] = repo.status
        elif repo.status != RepositoryStatus.READY.value:
            f["repository"] = "unreachable"
        else:
            f["repository"] = "ready"
        f["copy"], f["not_in_copy"] = await self._copy_fact(db, mig, stack, repo)
        f["items"] = mig.items
        f["items_added"] = self._items_added(mig)
        f["has_definition"] = await bundles.latest(db, mig.stack_id) is not None
        _items, system, _network = mp.items_of(comps)
        f["system_binds"] = system
        f["file_binds"] = mp.file_binds(facts.get("source"))
        f["own_ids"] = [str(mig.id)]
        f["own_paths"] = mp.ledger_names(mig.arrival_objects, "bind")
        f["own_networks"] = mp.ledger_names(mig.arrival_objects, "network")
        f["own_volumes"] = mp.ledger_names(mig.arrival_objects, "volume", filled=True)
        earlier = await arrival.attempts(db, mig)
        if earlier:
            f["retry_ids"] = [str(e.id) for e in earlier]
            f["retry_paths"] = arrival.filled(earlier, "bind")
            f["retry_volumes"] = arrival.filled(earlier, "volume")
            f["retry_at"] = earlier[0].created_at.isoformat()
        f["written"] = arrival.written(mig, earlier)
        f["own_images"] = arrival.own_images(mig, earlier)
        # Claims of other stacks on the key, Portainer stacks of that name on the arrival.
        taken: list[str] = []
        claim = await db.scalar(
            select(StackKeyClaim).where(
                StackKeyClaim.node_id == mig.target_node_id,
                StackKeyClaim.key == (mig.expected_key or ""),
                StackKeyClaim.closed_at.is_(None),
                or_(StackKeyClaim.migration_id.is_(None), StackKeyClaim.migration_id != mig.id),
            )
        )
        if claim is not None:
            taken.append(mig.expected_key or "")
        route = dict(extra or {})
        f["route"] = route.get("route")
        f["route_reason"] = route.get("route_reason")
        for fact in ("arrival_docker", "old_in_portainer", "portainer_changed", "lost"):
            f[fact] = route.get(fact)
        if route.get("portainer_taken"):
            taken.append(f"portainer:{route['portainer_taken']}")
        mig.recreate_route = f["route"]
        mig.route_reason = f.get("route_reason")
        f["names_taken"] = taken
        f["stack_check"] = (facts.get("stack") or {}).get("failure")
        same = (None, DefinitionDrift.NONE.value, DefinitionDrift.NOT_APPLICABLE.value)
        f["drift"] = stack is not None and stack.definition_drift not in same
        f["platforms"] = (
            origin.architecture if origin else None,
            target.architecture if target else None,
        )
        return f

    @staticmethod
    def _items_added(mig: StackMigration) -> list[str]:
        """Volumes and folders the last pre-copy did not prepare."""
        prepared = ((mig.result or {}).get("precopy") or {}).get("items")
        return mp.added_items(list(mig.items), prepared)

    async def _portainer_of(self, db: AsyncSession, node_id: UUID) -> tuple[Any, int] | None:
        from ferryway_central.portainer.sync import access_of

        node = await db.get(Node, node_id)
        keys = self.runtime.keys
        if (
            node is None
            or node.portainer_instance_id is None
            or node.portainer_endpoint_id is None
            or keys is None
            or self.runtime.portainer is None
        ):
            return None
        inst = await db.get(PortainerInstance, node.portainer_instance_id)
        if inst is None:
            return None
        return access_of(inst, keys.db_secrets), int(node.portainer_endpoint_id)

    async def _copy_fact(
        self, db: AsyncSession, mig: StackMigration, stack: Stack | None, repo: Repository | None
    ) -> tuple[dict[str, Any], list[str]]:
        """Which copy the pre-copy starts from (design point 7; :meth:`_choose_source`)."""
        copy = await self._newest_copy(
            db, mig.stack_id, repo, hot_ok=not (stack and stack.has_database)
        )
        not_in = await mc.lacking(db, copy, list(mig.items)) if copy is not None else []
        date = copy.snapshot_time.isoformat() if copy is not None and copy.snapshot_time else None
        if stack is not None and stack.has_database:
            if copy is None:
                return {"outcome": "database_none", "date": None}, []
            age = utcnow() - (copy.snapshot_time or copy.created_at)
            return {
                "outcome": "database_old" if age > m.PRECOPY_FRESH else "recent",
                "date": date,
            }, not_in
        if (
            copy is not None
            and utcnow() - (copy.snapshot_time or copy.created_at) <= m.PRECOPY_FRESH
            and not not_in
        ):
            return {"outcome": "recent", "date": date}, []
        return {"outcome": "hot", "date": None}, []

    async def _newest_copy(
        self, db: AsyncSession, stack_id: UUID, repo: Repository | None, *, hot_ok: bool
    ) -> BackupCopy | None:
        if repo is None:
            return None
        query = (
            select(BackupCopy)
            .where(
                BackupCopy.stack_id == stack_id,
                BackupCopy.repository_id == repo.id,
                BackupCopy.status.in_(LIVE_COPY_STATES),
                BackupCopy.definition_only.is_(False),
                BackupCopy.kind != CopyKind.IMAGE.value,
            )
            .order_by(BackupCopy.created_at.desc())
            .limit(1)
        )
        if not hot_ok:
            query = query.where(BackupCopy.hot.is_(False))
        copy: BackupCopy | None = await db.scalar(query)
        return copy

    async def evaluate(self, mid: UUID, generation: int) -> None:
        await self._stack_of(mid)
        route = await self._route(mid)
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None or mig.state not in (S.CHECKING.value, S.SWITCH_CHECKING.value):
                return
            if mig.generation != generation:
                return  # the checks were started again meanwhile
            facts = await self._facts(db, mig, route)
            rows = ck.build(facts)
            pre = dict(mig.preflight or {})
            accepted = (mig.choices or {}).get("accepted") or []
            rows, accepted = ck.merge(pre.get("checks"), rows, accepted)
            pre["checks"] = rows
            pre["pending"] = False
            mig.preflight = pre
            mig.choices = {**(mig.choices or {}), "accepted": accepted}
            mig.preflight_at = utcnow()
            mig.state = str((mig.result or {}).get("after_checks") or S.READY.value)
            mig.updated_at = utcnow()
            await db.commit()

    # --- stretches ------------------------------------------------------------------------

    async def _check_gate(self, mig: StackMigration) -> None:
        if mig.preflight_at is None or utcnow() - mig.preflight_at > m.CHECKS_VALID:
            raise MigrationRefusedError("the checks are older than 30 minutes", code="checks_stale")
        verdict = ck.verdict(
            (mig.preflight or {}).get("checks") or [], (mig.choices or {}).get("accepted") or []
        )
        if verdict is not None:
            raise MigrationRefusedError("the checks do not allow this step", code=verdict)

    async def start_stretch(
        self,
        mid: UUID,
        type_: str,
        user: str,
        *,
        copy_first: bool = True,
        arrival_lost: bool = False,
        confirm: Confirm | None = None,
    ) -> UUID:
        """Create the parent of a stretch (``waiting``); ``confirm(db, row)`` runs in the
        accepting transaction (the API spends the step-up code and audits there)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if await self.runtime.recovery_hold.held(db):
                raise MigrationRefusedError(hold.MESSAGE, code="recovery_hold")
            if (mig.result or {}).get("stretch"):
                running = await db.get(Operation, UUID(str(mig.result["stretch"])))
                if running is not None and running.status not in FINAL:
                    raise MigrationRefusedError("a step of this migration runs", code="wrong_state")
            allowed = {
                m.TYPE_PRECOPY: (S.READY.value, S.PRECOPIED.value, S.ROLLED_BACK.value),
                m.TYPE_SWITCH: (S.PRECOPIED.value, S.ROLLED_BACK.value),
                m.TYPE_RETURN: (S.PENDING_CONFIRMATION.value,),
                m.TYPE_CLEANUP: (S.PENDING_CONFIRMATION.value, S.CLEANING.value),
            }[type_]
            if mig.state not in allowed or await self._standalone_open(db, mig):
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            if type_ in (m.TYPE_PRECOPY, m.TYPE_SWITCH):
                if self._origin_down(mig):
                    raise MigrationRefusedError(
                        "the stack did not start on the old node: start it there first",
                        code="wrong_state",
                    )
                if type_ == m.TYPE_SWITCH and self._items_added(mig):
                    raise MigrationRefusedError(
                        "the stack has volumes or folders the pre-copy did not prepare",
                        code="items_changed",
                    )
                await self._check_gate(mig)
                if await db.scalar(
                    select(Operation.id).where(
                        Operation.stack_id == mig.stack_id,
                        Operation.type == _DESTINATION_CHANGE,
                        Operation.status.in_(bm.ACTIVE),
                    )
                ):
                    raise MigrationRefusedError(
                        "a destination change runs", code="destination_change_running"
                    )
                if self.runtime.schedules is not None and await self._round_running(db, mig):
                    raise MigrationRefusedError(
                        "a round backs up this stack now", code="round_running"
                    )
            if type_ == m.TYPE_RETURN:
                if arrival_lost:
                    target = await db.get(Node, mig.target_node_id)
                    if not self._lost(target, m.ARRIVAL_LOST):
                        raise MigrationRefusedError(
                            "the new node is not lost", code="arrival_not_lost"
                        )
                elif not self._connected(mig.target_node_id):
                    raise MigrationRefusedError(
                        "the new node is not connected", code="arrival_unreachable"
                    )
                elif not copy_first and (mig.result or {}).get("origin_data") == "partial":
                    raise MigrationRefusedError(
                        "the data on the old node are partly overwritten: bring them back whole",
                        code="origin_data_partial",
                    )
                if await back.key_taken(db, mig):
                    raise MigrationRefusedError(
                        "another stack uses this name on the old node", code="origin_key_taken"
                    )
                if not self._connected(mig.origin_node_id):
                    raise MigrationRefusedError(
                        "the old node is not connected", code="origin_unreachable"
                    )
            if confirm is not None:
                await confirm(db, mig)
            if type_ == m.TYPE_PRECOPY:
                arrival.take_over(mig, await arrival.attempts(db, mig))
            node_id = (
                mig.origin_node_id
                if type_ == m.TYPE_CLEANUP or arrival_lost
                else mig.target_node_id
            )
            deadline = now + (m.CLEANUP_QUEUE if type_ == m.TYPE_CLEANUP else m.QUEUE_DEADLINE)
            parent = Operation(
                type=type_,
                node_id=node_id,
                stack_id=mig.stack_id,
                status=OperationStatus.PENDING.value,
                requested_by=user,
                params={"copy_first": copy_first, "arrival_lost": arrival_lost}
                if type_ == m.TYPE_RETURN
                else {},
                deadline_at=deadline,
                created_at=now,
                migration_id=mig.id,
            )
            db.add(parent)
            await db.flush()
            for position, name in enumerate(m.STEPS[type_]):
                db.add(OperationStep(operation_id=parent.id, name=name, position=position))
            column = {
                m.TYPE_PRECOPY: "precopy_operation_id",
                m.TYPE_SWITCH: "switch_operation_id",
                m.TYPE_RETURN: "return_operation_id",
                m.TYPE_CLEANUP: "cleanup_operation_id",
            }[type_]
            setattr(mig, column, parent.id)
            if type_ == m.TYPE_CLEANUP and mig.confirmed_at is None:
                mig.confirmed_at, mig.confirmed_by = now, user
            mig.state = _STRETCH_STATE[type_]
            mig.step = None
            mig.phase = None
            mig.failure_step = None
            mig.failure_reason = None
            mig.updated_at = now
            if type_ == m.TYPE_SWITCH:
                # Of an earlier switch that was undone: the stack runs until this one's stop.
                mig.first_stop_at = None
                mig.downtime_ms = None
            keep = {
                k: v
                for k, v in (mig.result or {}).items()
                if k
                in (
                    "precopy",
                    "after_checks",
                    "reminded",
                    "addresses",
                    "rollback_left",
                    "was_rolled_back",
                    "origin_healthy",
                    "updates",
                )
                or (type_ in (m.TYPE_RETURN, m.TYPE_CLEANUP) and k in back.KEPT)
            }
            moved = (mig.result or {}).get("move")
            if moved and type_ == m.TYPE_SWITCH:
                # The environments stay known until the record of an earlier one is put right.
                moved = {k: moved[k] for k in ("old", "new") if k in moved}
            if moved:
                keep["move"] = moved
            mig.result = {**keep, "stretch": str(parent.id), "children": []}
            parent_id = parent.id
            await db.commit()
        self.spawn(self.advance(mid))
        return parent_id

    async def _round_running(self, db: AsyncSession, mig: StackMigration) -> bool:
        return bool(
            await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == mig.stack_id,
                    Operation.type == bm.TYPE_BACKUP,
                    Operation.schedule_id.is_not(None),
                    Operation.status.in_(
                        (OperationStatus.SENT.value, OperationStatus.RUNNING.value)
                    ),
                )
            )
        )

    async def advance(self, mid: UUID) -> None:
        lock = self._locks.setdefault(mid, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            for _ in range(60):
                if not await self._advance_once(mid):
                    return

    async def _stretch(self, db: AsyncSession, mig: StackMigration) -> Operation | None:
        text = (mig.result or {}).get("stretch")
        return await db.get(Operation, UUID(str(text))) if text else None

    async def _stretch_open(self, db: AsyncSession, mig: StackMigration) -> bool:
        parent = await self._stretch(db, mig)
        return (parent is not None and parent.status not in FINAL) or await self._standalone_open(
            db, mig
        )

    async def _put_back(self, mid: UUID) -> None:
        """Git updates put back (:mod:`~ferryway_central.portainer.updates`), never while a
        step of the same migration runs."""
        lock = self._locks.setdefault(mid, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            await updates.put_back(self.runtime, StackMigration, mid)

    async def _pause(self, seconds: float) -> None:
        self.stop_if_closing()
        await asyncio.sleep(seconds)

    async def _advance_once(self, mid: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                return False
            parent = await self._stretch(db, mig)
            if parent is None or parent.status in FINAL:
                return False
            inherited = await hold.inherited(self.runtime.recovery_hold, db, parent.created_at)
            status = parent.status
            state = dict(mig.result or {})
            phase, phase_until = mig.phase, mig.phase_until
            cancel = parent.cancel_requested_at is not None
            current = _uuid(state.get("current")) if state.get("current") else None
            child = await db.get(Operation, current) if current else None
            handling, position = state.get("handling") or {}, self._position(mig)
        if inherited:
            await self._close_inherited(mid)
            return False
        if status == OperationStatus.PENDING.value:
            return await self._begin(mid)
        if status != OperationStatus.RUNNING.value:
            return False
        if phase in ("waiting_portainer", "waiting_meta"):
            if phase == "waiting_portainer" and cancel and not state.get("cancel_handled"):
                await self._patch(mid, cancel_handled=True)
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    mig2.phase = None
                    await db.commit()
                return await self._rollback(mid, "cancelled")
            retry_at = state.get("retry_at")
            if (
                retry_at
                and datetime.fromisoformat(retry_at) > utcnow()
                and not state.get("retry_now")
            ):
                return False
            return await self._phase(mid, phase, phase_until)
        if child is not None and child.status not in FINAL:
            if cancel and not state.get("cancel_sent") and self._cancellable_child(state, child):
                await self._patch(mid, cancel_sent=True)
                if child.type == bm.TYPE_BACKUP and self.runtime.backups is not None:
                    with contextlib.suppress(Exception):
                        await self.runtime.backups.cancel(child.id)
                else:
                    await self.cancel_child(child.id)
            return False
        if child is not None:
            # The step it ends is noted with the clearing: were its handling to fail halfway
            # (the database is busy, the central stops), it is done again, never skipped.
            await self._patch(
                mid, current=None, handling={"child": str(child.id), "position": position}
            )
        elif handling:
            if handling.get("position") != position:
                await self._patch(mid, handling=None)  # handled: only this note was left
                return True
            async with self.runtime.session_factory() as db:
                child = await db.get(Operation, UUID(str(handling["child"])))
        if child is not None:
            await self._on_child_done(mid, child)
            await self._patch(mid, handling=None)
            return True
        return await self._next(mid)

    @staticmethod
    def _position(mig: StackMigration) -> list[str | None]:
        """Where the stretch is: its step and, during a rollback, the rollback's phase. Every
        handler of a finished child moves it, or does nothing a repetition would change."""
        bag = mig.result or {}
        undoing = bag.get("rollback") or bag.get("way_back") or {}
        return [mig.step, undoing.get("phase")]

    def _cancellable_child(self, state: dict[str, Any], child: Operation) -> bool:
        if child.type in (rm.TYPE_STACK_START, rm.TYPE_STACK_STOP, m.TYPE_STACK_REMOVE):
            return False
        return not state.get("rollback")

    async def _begin(self, mid: UUID) -> bool:
        """Leave ``waiting``: every lock in one transaction (both nodes exclusive and the
        repository shared; the cleanup the old node only), waiting backups of the stack
        skipped, the reserved claim of the pre-copy."""
        await self._stack_of(mid)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            type_ = parent.type
            if parent.cancel_requested_at is not None:
                await self._end(
                    db,
                    mig,
                    parent,
                    OperationStatus.CANCELLED,
                    "cancelled",
                    self._back_state(mig, type_),
                )
                await db.commit()
                return False
            if parent.deadline_at <= now:
                await self._end(
                    db,
                    mig,
                    parent,
                    OperationStatus.SKIPPED,
                    "queue_expired",
                    self._back_state(mig, type_),
                )
                await db.commit()
                return False
            if type_ == m.TYPE_CLEANUP and not self._connected(mig.origin_node_id):
                return False  # waits for the old node (page: "waiting for <node>")
            wanted: list[tuple[LockResource, UUID, LockMode]] = [
                (LockResource.NODE, mig.origin_node_id, LockMode.EXCLUSIVE)
            ]
            repo = await self._repository(db, mig.stack_id)
            if type_ != m.TYPE_CLEANUP:
                if not (parent.params or {}).get("arrival_lost"):
                    wanted.append((LockResource.NODE, mig.target_node_id, LockMode.EXCLUSIVE))
                if repo is not None:
                    wanted.append((LockResource.REPOSITORY, repo.id, LockMode.SHARED))
            if not await locks.try_acquire(db, parent.id, wanted):
                await db.rollback()
                return False
            if type_ in (m.TYPE_PRECOPY, m.TYPE_SWITCH):
                await db.execute(
                    update(Operation)
                    .where(
                        Operation.stack_id == mig.stack_id,
                        Operation.type == bm.TYPE_BACKUP,
                        Operation.status == OperationStatus.PENDING.value,
                        Operation.parent_id.is_(None),
                    )
                    .values(
                        status=OperationStatus.SKIPPED.value,
                        finished_at=now,
                        failure_reason="migration_in_progress",
                        detail="skipped: a migration step of the stack started",
                    )
                    .execution_options(synchronize_session=False)
                )
            if type_ == m.TYPE_PRECOPY and not await db.scalar(
                select(StackKeyClaim.id).where(
                    StackKeyClaim.migration_id == mig.id,
                    StackKeyClaim.closed_at.is_(None),
                    StackKeyClaim.kind == ClaimKind.RESERVED.value,
                )
            ):
                db.add(
                    StackKeyClaim(
                        node_id=mig.target_node_id,
                        key=mig.expected_key or "",
                        stack_id=mig.stack_id,
                        kind=ClaimKind.RESERVED.value,
                        migration_id=mig.id,
                        created_at=now,
                    )
                )
                try:
                    async with db.begin_nested():
                        await db.flush()
                except IntegrityError:
                    await self._end(
                        db,
                        mig,
                        parent,
                        OperationStatus.FAILED,
                        "checks_failed",
                        S.FAILED.value,
                        step="recheck",
                    )
                    await db.commit()
                    return False
            parent.status = OperationStatus.RUNNING.value
            parent.started_at = now
            mig.result = {**(mig.result or {}), "repository_id": str(repo.id) if repo else None}
            await self._goto(db, mig, "recheck")
            await db.commit()
        if self.runtime.catalog is not None and type_ == m.TYPE_PRECOPY:
            with contextlib.suppress(Exception):
                self.runtime.catalog.notify_config_change()
        if self.runtime.portainer_backups is not None:
            # Running since the commit above, so no backup of Portainer starts any more; one
            # that is in progress ends here, before anything is stopped.
            await self.runtime.portainer_backups.let_finish(mig)
        problem = await self._recheck(mid, type_)
        if problem is not None:
            return await self._fail(mid, problem, step="recheck")
        if type_ == m.TYPE_RETURN:
            return await back.first_step(self, mid)
        if type_ == m.TYPE_PRECOPY:
            # The switch reads the definition again and refuses one that is not the pre-copy's.
            # The latest version may be another node's (after a return: the Compose hashes are
            # the same there, so no inventory reads it again) or older than an edit.
            await self._read_definition(mig.stack_id)
        first = {
            m.TYPE_PRECOPY: "prepare",
            m.TYPE_SWITCH: "definition",
            m.TYPE_CLEANUP: "portainer",
        }[type_]
        return await self._go(mid, first, done="recheck")

    def _back_state(self, mig: StackMigration, type_: str) -> str:
        """Where a stretch that changed nothing leaves the migration."""
        if type_ == m.TYPE_PRECOPY:
            return str((mig.result or {}).get("after_checks") or S.READY.value)
        if type_ == m.TYPE_SWITCH:
            return (
                S.ROLLED_BACK.value
                if (mig.result or {}).get("was_rolled_back")
                else S.PRECOPIED.value
            )
        if type_ == m.TYPE_RETURN:
            return S.PENDING_CONFIRMATION.value
        return S.CLEANING.value

    async def _recheck(self, mid: UUID, type_: str) -> str | None:
        """Fast checks right after the locks: a problem fails with nothing changed."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            stack = await db.get(Stack, mig.stack_id)
            if stack is None or stack.deleted_at is not None:
                return "stack_deleted"
            parent = await self._stretch(db, mig)
            lost = bool(((parent.params if parent else None) or {}).get("arrival_lost"))
            needed = [mig.origin_node_id] if lost else [mig.origin_node_id, mig.target_node_id]
            for node_id in needed:
                node = await db.get(Node, node_id)
                if (
                    node is None
                    or node.deleted_at is not None
                    or node.status != NodeStatus.ACTIVE.value
                ):
                    return "node_revoked"
            if type_ in (m.TYPE_PRECOPY, m.TYPE_SWITCH):
                if stack.node_id != mig.origin_node_id:
                    return "checks_failed"
                if not self._connected(mig.target_node_id) or not self._connected(
                    mig.origin_node_id
                ):
                    return "checks_failed"
            if type_ == m.TYPE_RETURN:
                if lost and self._connected(mig.target_node_id):
                    return "arrival_back"
                if not lost and not self._connected(mig.target_node_id):
                    return "arrival_unreachable"
                if not self._connected(mig.origin_node_id):
                    return "origin_unreachable"
                if await back.key_taken(db, mig):
                    return "origin_key_taken"
            target, origin = mig.target_node_id, mig.origin_node_id
            key = mig.expected_key
            moves = mig.recreate_route == move.ROUTE
        if moves and type_ in (m.TYPE_SWITCH, m.TYPE_RETURN):
            asked = await move.problem(self, mid, arrived=type_ == m.TYPE_RETURN, lost=lost)
            if asked is not None:
                return asked
        if type_ == m.TYPE_SWITCH:
            if not await self._fresh_inventory(target) or not await self._fresh_inventory(origin):
                return "checks_stale"
            async with self.runtime.session_factory() as db:
                inv = await self._inventory(db, target)
            if any(s.get("key") == key for s in inv.get("stacks") or []):
                return "checks_failed"
        if type_ == m.TYPE_RETURN:
            if not await self._fresh_inventory(origin):
                return "origin_unreachable"
            async with self.runtime.session_factory() as db:
                inv = await self._inventory(db, origin)
            if not any(s.get("key") == key for s in inv.get("stacks") or []):
                return "origin_gone"
            if mp.runs(inv, {key or ""}):
                return "remnant_running"
        if type_ == m.TYPE_CLEANUP:
            if not await self._fresh_inventory(origin):
                return "origin_unreachable"
            async with self.runtime.session_factory() as db:
                inv = await self._inventory(db, origin)
            for s in inv.get("stacks") or []:
                if s.get("key") != key:
                    continue
                if any(str(c.get("state")) == "running" for c in s.get("containers") or []):
                    return "remnant_running"
        return None

    async def _new_child(
        self, mid: UUID, type_: str, node_id: UUID, params: dict[str, Any]
    ) -> UUID:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            if type_ in m.READING_TYPES or type_ in m.WRITING_TYPES:
                params = {**params, "repository_id": (mig.result or {}).get("repository_id")}
            params.setdefault(
                "timeout_s", int(m.TIMEOUTS.get(type_, timedelta(minutes=10)).total_seconds())
            )
            op = await self.create_child(
                db,
                type_=type_,
                node_id=node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=parent.id,
                requested_by=SYSTEM,
                params=params,
                now=now,
                migration_id=mig.id,
            )
            mig.result = {
                **(mig.result or {}),
                "current": str(op.id),
                "children": [*((mig.result or {}).get("children") or []), str(op.id)],
            }
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return op_id

    async def _backup_child(self, mid: UUID) -> bool:
        """A stage 6 backup under the stretch's locks (``copy_kind = migration``)."""
        backups = self.runtime.backups
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            stack_id, parent_id = mig.stack_id, parent.id
        if backups is None:
            return await self._fail(mid, "precopy_failed")
        try:
            op_id, _queued = await backups.request(
                stack_id, SYSTEM, kind=CopyKind.MIGRATION, parent_id=parent_id, migration_id=mid
            )
        except StackError as err:
            log.info("migration %s: backup refused (%s)", mid, err.code)
            return await self._fail(mid, "precopy_failed")
        await self._patch(mid, current=str(op_id))
        return False

    # --- ends ---------------------------------------------------------------------------

    async def _end(
        self,
        db: AsyncSession,
        mig: StackMigration,
        parent: Operation,
        status: OperationStatus,
        reason: str | None,
        state: str,
        *,
        step: str | None = None,
    ) -> None:
        now = utcnow()
        parent.status = status.value
        parent.finished_at = now
        parent.failure_reason = None if status == OperationStatus.SUCCEEDED else reason
        for row in await db.scalars(
            select(OperationStep).where(OperationStep.operation_id == parent.id)
        ):
            if row.state == StepState.RUNNING.value:
                row.state = (
                    StepState.DONE if status == OperationStatus.SUCCEEDED else StepState.FAILED
                ).value
                row.finished_at = now
                if reason and status != OperationStatus.SUCCEEDED:
                    row.message = reason
            elif row.state == StepState.PENDING.value:
                row.state = StepState.SKIPPED.value
        await locks.release(db, parent.id)
        mig.state = state
        mig.phase = None
        mig.phase_until = None
        if status != OperationStatus.SUCCEEDED:
            mig.failure_step = step or mig.step
            mig.failure_reason = reason
        mig.updated_at = now
        mig.result = {
            **(mig.result or {}),
            "current": None,
            "handling": None,
            "queue": None,
            "head": None,
        }
        if state in FINAL_STATES:
            await self._settle_final(db, mig, now)

    async def _settle_final(self, db: AsyncSession, mig: StackMigration, now: datetime) -> None:
        """Final state: the reserved claim is closed (``rolled_back``) unless it became the
        stack's key; hot copies go at the next forget step (owner question 9)."""
        mig.closed_at = mig.closed_at or now
        for claim in await db.scalars(
            select(StackKeyClaim).where(
                StackKeyClaim.migration_id == mig.id,
                StackKeyClaim.closed_at.is_(None),
                StackKeyClaim.kind == ClaimKind.RESERVED.value,
            )
        ):
            claim.closed_at, claim.closed_reason = now, "rolled_back"
        mig.network_specs = None  # nothing is created on the new node any more
        self._after_final.add(mig.stack_id)

    async def _forget_after_final(self) -> None:
        maintenance = self.runtime.maintenance
        if not self._after_final or maintenance is None:
            self._after_final.clear()
            return
        ids = list(self._after_final)
        self._after_final.clear()
        with contextlib.suppress(Exception):
            await maintenance.after_round(ids)

    async def _fail(self, mid: UUID, reason: str, *, step: str | None = None) -> bool:
        """A stretch ends with nothing changed on the old node (pre-copy: ``failed``; switch
        before the stop: back to ``precopied``; return: ``pending_confirmation``; cleanup:
        ``cleaning`` with "Retry the cleanup")."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            type_ = parent.type
            cancelled = reason == "cancelled"
            if type_ == m.TYPE_PRECOPY:
                state = S.CANCELLED.value if cancelled else S.FAILED.value
            else:
                state = self._back_state(mig, type_)
            if reason in ("node_revoked", "stack_deleted") and type_ in (
                m.TYPE_PRECOPY,
                m.TYPE_SWITCH,
            ):
                state = S.FAILED.value
            status = OperationStatus.CANCELLED if cancelled else OperationStatus.FAILED
            await self._end(db, mig, parent, status, reason, state, step=step)
            if type_ == m.TYPE_CLEANUP:
                mig.result = {**(mig.result or {}), "cleanup_failed": True}
            await self._audit(db, f"{type_}.failed", mig, reason=reason)
            await db.commit()
        if reason == "remnant_running" and self.runtime.restores is not None:
            async with self.runtime.session_factory() as db:
                claim = await db.scalar(
                    select(StackKeyClaim.id).where(
                        StackKeyClaim.migration_id == mid,
                        StackKeyClaim.kind == ClaimKind.REMNANT.value,
                        StackKeyClaim.closed_at.is_(None),
                    )
                )
            if claim is not None:
                self.spawn(self.runtime.restores.stop_remnant(claim))
        await self._forget_after_final()
        return False

    # --- steps ----------------------------------------------------------------------------

    async def _next(self, mid: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            type_, step = parent.type, mig.step or "recheck"
            state = dict(mig.result or {})
            cancel = parent.cancel_requested_at is not None
        if state.get("central_restarted") and not state.get("restart_handled"):
            await self._patch(mid, restart_handled=True)
            if type_ == m.TYPE_SWITCH and (
                step in ("recheck", "definition", "updates")
                or (step == "stop" and not state.get("stopped"))
            ):
                return await self._fail(mid, "central_restarted")
            if type_ == m.TYPE_SWITCH and step in _FORWARD and not state.get("rollback"):
                return await self._rollback(mid, "central_restarted")
        if cancel and not state.get("cancel_handled"):
            if type_ == m.TYPE_PRECOPY:
                await self._patch(mid, cancel_handled=True)
                return await self._fail(mid, "cancelled")
            if (
                type_ == m.TYPE_SWITCH
                and step in m.CANCELLABLE_SWITCH_STEPS
                and not state.get("rollback")
            ):
                await self._patch(mid, cancel_handled=True)
                if step in ("recheck", "definition", "updates", "stop") and not state.get(
                    "stopped"
                ):
                    return await self._fail(mid, "cancelled")
                return await self._rollback(mid, "cancelled")
        if state.get("rollback"):
            return await self._rollback_next(mid)
        handlers: dict[str, Callable[[UUID, str], Awaitable[bool]]] = {
            m.TYPE_PRECOPY: self._precopy_next,
            m.TYPE_SWITCH: self._switch_next,
            m.TYPE_RETURN: partial(back.next_step, self),
            m.TYPE_CLEANUP: self._cleanup_next,
        }
        return await handlers[type_](mid, step)

    async def _on_child_done(self, mid: UUID, child: Operation) -> None:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            type_, step = parent.type, mig.step or ""
            state = dict(mig.result or {})
        if child.type == rm.TYPE_DATA and type_ in (m.TYPE_PRECOPY, m.TYPE_SWITCH):
            await arrival.note_written(self, mid, child)
        if state.get("rollback"):
            await self._rollback_done(mid, child)
            return
        if (
            type_ == m.TYPE_SWITCH
            and state.get("central_restarted")
            and not state.get("restart_handled")
            and step in _FORWARD
            and step != "stop"
        ):
            # Never forward after a restart (design "Central restart"): the rollback.
            await self._patch(mid, restart_handled=True)
            if step == "recreate" and await guard.created_nothing(self, child):
                await self._patch(mid, arrival_touched=False)
            await self._rollback(mid, "central_restarted")
            return
        handlers: dict[str, Callable[[UUID, str, Operation], Awaitable[None]]] = {
            m.TYPE_PRECOPY: self._precopy_done,
            m.TYPE_SWITCH: self._switch_done,
            m.TYPE_RETURN: partial(back.step_done, self),
            m.TYPE_CLEANUP: self._cleanup_done,
        }
        await handlers[type_](mid, step, child)

    # --- phase B: pre-copy ------------------------------------------------------------------

    async def _precopy_next(self, mid: UUID, step: str) -> bool:
        await self._stack_of(mid)
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            state = dict(mig.result or {})
            facts = (mig.preflight or {}).get("facts") or {}
            target, origin = mig.target_node_id, mig.origin_node_id
            items = list(mig.items)
            ledger = list(mig.arrival_objects or [])
            stack = await db.get(Stack, mig.stack_id)
            has_db = bool(stack and stack.has_database)
            repo = await self._repository(db, mig.stack_id)
            source_copy = (
                await db.get(BackupCopy, mig.source_copy_id) if mig.source_copy_id else None
            )
            absent_items = (
                set(await mc.lacking(db, source_copy, items)) if source_copy is not None else set()
            )
            own_images = arrival.own_images(mig, await arrival.attempts(db, mig))
            described = routes.described(mig.recreate_route, mig.route_reason)
            from_registry = self._from_registry(mig)
        if step == "prepare":
            queue = state.get("queue")
            if queue is None:
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    items = mig2.items = await guard.items_now(db, mig2)
                    await db.commit()
                queue = []
                absent = {
                    str(n.get("name"))
                    for n in (facts.get("arrival") or {}).get("networks") or []
                    if n.get("status") == "absent"
                } | specs.moved_subnets(facts)
                for n in (facts.get("source") or {}).get("networks") or []:
                    name = str((n.get("spec") or {}).get("name") or "")
                    if name in absent and (n.get("external") or described):
                        queue.append({"what": "network", "name": name})
                for it in items:
                    if it["kind"] == "volume":
                        queue.append({"what": "volume", "name": it["target"]})
                await self._patch(mid, queue=queue)
            if not queue:
                return await self._go(mid, "source", done="prepare")
            head, rest = queue[0], queue[1:]
            await self._patch(mid, queue=rest, head=head)
            if head["what"] == "network":
                await self._new_child(
                    mid, rm.TYPE_NETWORK_CREATE, target, {"network": head["name"]}
                )
            else:
                await self._new_child(mid, rm.TYPE_VOLUME_CREATE, target, {"volume": head["name"]})
            return False
        if step == "source":
            copy = await self._choose_source(mid, repo, has_db)
            if copy is not None:
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    mig2.source_copy_id = copy
                    await self._goto(db, mig2, "data", done="source")
                    await db.commit()
                return True
            if has_db:
                return await self._backup_child(mid)
            if repo is not None:
                # A hot copy writes through the data path only: the repository is opened (and
                # created when it never was) first, as the backup service does before a stage
                # 6 backup.
                try:
                    await self.runtime.backup_storage.ensure_repository(repo.id)
                except StorageError as err:
                    log.info("migration %s: repository not ready (%s)", mid, err.code)
                    return await self._fail(mid, "precopy_failed")
            # It reads every file and compares them with the parent of the final copy.
            async with self.runtime.session_factory() as db:
                last = await self._newest_copy(db, stack.id, repo, hot_ok=False)
            await self._copy_child(
                mid, mode="hot", parent_snapshot=last.data_snapshot_id if last else ""
            )
            return False
        if step == "data":
            if source_copy is None or state.get("data_sent"):
                return await self._go(mid, "images", done="data")
            filled = set(mp.ledger_names(ledger, "volume", filled=True)) | set(
                mp.ledger_names(ledger, "bind", filled=True)
            )
            data_items = [
                {**it, "overwrite_nonempty": it["target"] in filled}
                for it in items
                if it["source"] not in absent_items
            ]
            if not data_items:
                return await self._go(mid, "images", done="data")
            await self._patch(mid, data_sent=True)
            await self._new_child(
                mid,
                rm.TYPE_DATA,
                target,
                {"snapshot_id": source_copy.data_snapshot_id, "items": data_items},
            )
            return False
        if step == "images":
            phase = state.get("img") or "export"
            refs = ck.images_to_copy(
                facts.get("source"),
                facts.get("arrival"),
                own_images,
                from_registry=from_registry,
            )
            if phase == "export":
                if not refs:
                    return await self._go(mid, "images", img="pull")
                platform = str((facts.get("source") or {}).get("platform") or "")
                await self._patch(mid, img="exporting")
                await self._new_child(
                    mid, m.TYPE_IMAGE_EXPORT, origin, {"references": refs, "platform": platform}
                )
                return False
            if phase == "import":
                await self._patch(mid, img="importing")
                await self._image_import(mid, refs)
                return False
            if phase == "pull":
                meta = source_copy.meta_snapshot_id if source_copy is not None else None
                if not meta:
                    return await self._go(mid, "close", done="images")
                await self._patch(mid, img="pulling")
                await self._new_child(
                    mid, rm.TYPE_IMAGES_CHECK, target, {"meta_snapshot_id": meta, "pull": True}
                )
                return False
            return await self._go(mid, "close", done="images")
        if step == "close":
            return await self._precopy_close(mid)
        return False

    async def _final_reference(
        self,
        db: AsyncSession,
        stack_id: UUID,
        repo: Repository | None,
        source_copy_id: UUID | None = None,
    ) -> tuple[str, str | None]:
        """What a copy made under the hold starts from: the parent snapshot, or "" and why every
        file is read (:func:`.copies.final_full_check`)."""
        stack = await db.get(Stack, stack_id)
        last = await self._newest_copy(db, stack_id, repo, hot_ok=False)
        source = await db.get(BackupCopy, source_copy_id) if source_copy_id else None
        full = await mc.final_full_check(
            db,
            last,
            source if source is not None and source.hot else None,
            option=bool(stack is not None and stack.full_check),
        )
        return (last.data_snapshot_id if last is not None and full is None else ""), full

    async def _final_full_check(self, db: AsyncSession, mig: StackMigration) -> str | None:
        """For the page: why the switch's copy will read (or read) every file with the stack
        stopped. None before the pre-copy too, which may change it."""
        bag = mig.result or {}
        if mig.state in (S.PRECOPIED.value, S.SWITCH_CHECKING.value, S.ROLLED_BACK.value):
            if not bag.get("precopy"):
                return None
            repo = await self._repository(db, mig.stack_id)
            return (await self._final_reference(db, mig.stack_id, repo, mig.source_copy_id))[1]
        found: str | None = bag.get("final_full_check")
        return found

    async def _choose_source(self, mid: UUID, repo: Repository | None, has_db: bool) -> UUID | None:
        """Design point 7: the newest live data copy, younger than 24 h and with every volume
        and folder in it, or for a database stack any (never a hot one); None: a copy must be
        made. What the backups leave out would otherwise be read for the first time with the
        stack stopped."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            copy = await self._newest_copy(db, mig.stack_id, repo, hot_ok=not has_db)
            if copy is None:
                return None
            if has_db:
                return copy.id
            if await mc.lacking(db, copy, list(mig.items)):
                return None
        if utcnow() - (copy.snapshot_time or copy.created_at) <= m.PRECOPY_FRESH:
            return copy.id
        return None

    async def _copy_child(
        self,
        mid: UUID,
        *,
        mode: str,
        parent_snapshot: str = "",
        full_check: str | None = None,
        limit_s: int = 0,
        node_id: UUID | None = None,
        hold_id: str | None = None,
    ) -> UUID:
        """The copy of the stack's data on the old node, or on ``node_id`` under ``hold_id``
        (the return copies the new node's)."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            stack = await db.get(Stack, mig.stack_id)
            assert stack is not None
            version = await bundles.latest(db, mig.stack_id)
            comps = list(
                await db.scalars(select(Component).where(Component.stack_id == mig.stack_id))
            )
            containers = sorted(
                c.key for c in comps if c.kind == ComponentKind.CONTAINER.value and c.present
            )
            source = node_id or mig.origin_node_id
            if hold_id is None:
                hold_id = str(mig.stop_operation_id or "")
            items = list(mig.items)
            health = max(30, stack.health_timeout_minutes * 60)
        timeout = (
            m.TIMEOUTS[m.TYPE_COPY]
            if mode == "hot"
            else timedelta(seconds=limit_s) + timedelta(minutes=10)
        )
        return await self._new_child(
            mid,
            m.TYPE_COPY,
            source,
            {
                "mode": mode,
                "stack_key": stack.key,
                "volumes": [i["source"] for i in items if i["kind"] == "volume"],
                "binds": [i["source"] for i in items if i["kind"] == "bind"],
                "containers": containers,
                "parent_snapshot_id": parent_snapshot,
                "full_check": full_check,
                "downtime_limit_s": limit_s,
                "health_timeout_s": health,
                "hold_operation_id": hold_id if mode == "final" else "",
                "definition_version_id": str(version.id) if version else None,
                "timeout_s": int(timeout.total_seconds()),
            },
        )

    async def _image_import(self, mid: UUID, refs: list[str]) -> None:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            facts = (mig.preflight or {}).get("facts") or {}
            loaded = arrival.own_images(mig, await arrival.attempts(db, mig))
            outcomes = ck.image_outcomes(
                facts.get("source"),
                facts.get("arrival"),
                loaded,
                from_registry=self._from_registry(mig),
            )
            accepted = set((mig.choices or {}).get("accepted") or [])
            own = set(mp.ledger_names(mig.arrival_objects, "image"))
            newest: dict[str, BackupCopy] = {}
            for cid in mig.image_copy_ids or []:
                copy = await db.get(BackupCopy, UUID(cid))
                for ref in (copy.image_refs if copy is not None else None) or []:
                    assert copy is not None
                    reference = str(ref.get("reference"))
                    old = newest.get(reference)
                    if reference in refs and (old is None or old.created_at <= copy.created_at):
                        newest[reference] = copy
            items = []
            for reference, copy in sorted(newest.items()):
                for ref in copy.image_refs or []:
                    if str(ref.get("reference")) != reference:
                        continue
                    replace = reference in own or (
                        outcomes.get(reference) == "tag_exists" and "images.tag_exists" in accepted
                    )
                    items.append(
                        {
                            "snapshot_id": copy.data_snapshot_id,
                            "source_image_id": str(ref.get("image_id") or ""),
                            "references": [reference],
                            "tar_bytes": int(ref.get("tar_bytes") or 0),
                            "sha256": str(ref.get("sha256") or ""),
                            "replace_tag": replace,
                        }
                    )
            platform = str((facts.get("source") or {}).get("platform") or "")
            target = mig.target_node_id
        await self._new_child(
            mid, m.TYPE_IMAGE_IMPORT, target, {"images": items, "platform": platform}
        )

    async def _precopy_done(self, mid: UUID, step: str, child: Operation) -> None:
        ok = child.status == OperationStatus.SUCCEEDED.value
        res = child.result or {}
        now = utcnow()
        if child.status == OperationStatus.CANCELLED.value:
            await self._fail(mid, "cancelled")
            return
        if step == "prepare":
            created, existed = bool(res.get("created")), bool(res.get("existed"))
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid, with_for_update=True)
                assert mig is not None
                head = (mig.result or {}).get("head") or {}
                kind, name = str(head.get("what")), str(head.get("name"))
                rows = ((mig.preflight or {}).get("checks")) or []
                reusable = {
                    str(i.get("name")) if isinstance(i, dict) else str(i)
                    for r in rows
                    if r["check"] == "names"
                    and r["outcome"] in ("reusable", "own", "earlier_attempt")
                    for i in (r.get("params") or {}).get("items") or []
                }
                allowed = (
                    created
                    or kind == "network"
                    or name in mp.ledger_names(mig.arrival_objects, "volume")
                    or name in reusable
                )
                if ok and (created or existed) and allowed:
                    mig.arrival_objects = mp.ledger_add(
                        mig.arrival_objects, kind, name, created=created, filled=False, at=now
                    )
                    await db.commit()
                    return
            await self._fail(
                mid,
                "arrival_changed" if ok or failure_code(res) == "conflict" else "precopy_failed",
            )
            return
        if step == "source":
            if child.type == bm.TYPE_BACKUP:
                copy_id = await self._backup_copy(mid, child) if ok else None
            else:
                copy_id = await self._record_copy(child) if ok else None
            if copy_id is None:
                await self._fail(mid, "precopy_failed")
                return
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid, with_for_update=True)
                assert mig is not None
                mig.source_copy_id = copy_id
                if child.type == m.TYPE_COPY:
                    mig.hot_copy_id = copy_id
                await self._goto(db, mig, "data", done="source")
                await db.commit()
            return
        if step == "data":
            if not ok:
                await self._fail(mid, "precopy_failed")
                return
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid, with_for_update=True)
                assert mig is not None
                await self._goto(db, mig, "images", done="data")
                await db.commit()
            return
        if step == "images":
            if not ok:
                await self._fail(mid, "image_failed")
                return
            if child.type == m.TYPE_IMAGE_EXPORT:
                if await images.record(self, mid, child):
                    await self._patch(mid, img="import")
                else:
                    await self._fail(mid, "image_failed")
            elif child.type == m.TYPE_IMAGE_IMPORT:
                sent = {
                    str(ref): str(i.get("source_image_id") or "")
                    for i in (child.params or {}).get("images") or []
                    for ref in i.get("references") or []
                }
                async with self.runtime.session_factory() as db:
                    mig = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig is not None
                    for img in res.get("images") or []:
                        for ref in img.get("references") or []:
                            if str(ref) not in sent:
                                continue
                            mig.arrival_objects = mp.ledger_add(
                                mig.arrival_objects,
                                "image",
                                str(ref),
                                created=True,
                                filled=True,
                                at=now,
                                source_image_id=sent[str(ref)],
                                image_id=str(img.get("image_id") or ""),
                            )
                    mig.result = {**(mig.result or {}), "img": "pull"}
                    await db.commit()
            else:
                await self._patch(mid, img="done")

    async def _precopy_close(self, mid: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            copy = await db.get(BackupCopy, mig.source_copy_id) if mig.source_copy_id else None
            version = await bundles.latest(db, mig.stack_id)
            data = await db.scalar(
                select(OperationStep).where(
                    OperationStep.operation_id == parent.id, OperationStep.name == "data"
                )
            )
            data_ms = None
            if data is not None and data.started_at and data.finished_at:
                data_ms = int((data.finished_at - data.started_at).total_seconds() * 1000)
            precopy = {
                "copy_id": str(copy.id) if copy else None,
                "copy_time": copy.snapshot_time.isoformat()
                if copy and copy.snapshot_time
                else None,
                "hot": bool(copy and copy.hot),
                "finished_at": now.isoformat(),
                "duration_ms": int((now - (parent.started_at or now)).total_seconds() * 1000),
                # The switch does this step again with the stack stopped: the page's estimate.
                "data_ms": data_ms,
                "definition_version_id": str(version.id) if version else None,
                "items": mp.item_keys(mig.items),
            }
            mig.result = {
                **(mig.result or {}),
                "precopy": precopy,
                "after_checks": S.PRECOPIED.value,
            }
            await self._end(
                db, mig, parent, OperationStatus.SUCCEEDED, None, S.SWITCH_CHECKING.value
            )
            mig.expires_at = None
            await self._audit(db, "migration.precopied", mig)
            await db.commit()
        await self._start_checks(mid)
        return False

    async def _record_copy(self, child: Operation) -> UUID | None:
        """The copy row of a ``migration.copy`` (kind ``migration``), then its metadata
        snapshot by the backup service (stage 6)."""
        res = child.result or {}
        br = res.get("copy") or {}
        snapshot = str(br.get("snapshot_id") or "").strip()
        if failure_code(res) == "started_during_copy" or not bm.snapshot_id_ok(snapshot):
            return None
        repo_id = _uuid((child.params or {}).get("repository_id"))
        if repo_id is None:
            return None
        now = utcnow()
        async with self.runtime.session_factory() as db:
            by_operation = select(BackupCopy.id).where(BackupCopy.operation_id == child.id)
            existing: UUID | None = await db.scalar(by_operation)
            if existing is not None:
                return existing
            copy = mc.data_copy(child, repo_id, snapshot, now)
            try:
                async with db.begin_nested():
                    db.add(copy)
                    await db.flush()
            except IntegrityError:
                # The orphan scan recorded it meanwhile (or the id is another copy's: None).
                recorded: UUID | None = await db.scalar(by_operation)
                return recorded
            copy_id = copy.id
            await db.commit()
        backups = self.runtime.backups
        if backups is not None:
            self.spawn(backups.write_metadata(copy_id))
        return copy_id

    async def _backup_copy(self, mid: UUID, child: Operation) -> UUID | None:
        async with self.runtime.session_factory() as db:
            copy = await db.scalar(select(BackupCopy).where(BackupCopy.operation_id == child.id))
            if copy is None:
                return None
            copy.migration_id = mid
            copy_id: UUID = copy.id
            await db.commit()
        return copy_id

    # --- phase C: switch ------------------------------------------------------------------

    async def _switch_next(self, mid: UUID, step: str) -> bool:
        await self._stack_of(mid)
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            state = dict(mig.result or {})
            facts = (mig.preflight or {}).get("facts") or {}
            stack = await db.get(Stack, mig.stack_id)
            assert stack is not None
            target, origin = mig.target_node_id, mig.origin_node_id
            final = await db.get(BackupCopy, mig.final_copy_id) if mig.final_copy_id else None
            route = mig.recreate_route or "agent_description"
            reason = mig.route_reason
            from_registry = self._from_registry(mig)
            health = max(30, stack.health_timeout_minutes * 60)
            key = mig.expected_key or stack.key
            items = list(mig.items)
            ledger = list(mig.arrival_objects or [])
            first_stop = mig.first_stop_at
            max_down = stack.max_downtime_minutes
            old_portainer = (mig.origin_portainer_instance_id, mig.origin_portainer_stack_id)
        if step == "definition":
            await self._read_definition(mig.stack_id)
            async with self.runtime.session_factory() as db:
                mig2 = await db.get(StackMigration, mid, with_for_update=True)
                assert mig2 is not None
                version = await bundles.latest(db, mig2.stack_id)
                planned = ((mig2.result or {}).get("precopy") or {}).get("definition_version_id")
                if version is not None and planned and str(version.id) != planned:
                    await db.rollback()
                    return await self._fail(mid, "definition_changed", step="definition")
                items = await guard.items_now(db, mig2)
                if mp.item_keys(items) != mp.item_keys(mig2.items):
                    # Changed since the checks: the final copy would leave them out.
                    mig2.items = items
                    await db.commit()
                    return await self._fail(mid, "items_changed", step="definition")
                repo = await self._repository(db, mig2.stack_id)
                # Never the hot pre-copy: a write through a memory map may leave a file's dates as
                # they were, and restic would keep the content it read while the stack ran.
                parent_snap, full = await self._final_reference(
                    db, mig2.stack_id, repo, mig2.source_copy_id
                )
                await self._goto(db, mig2, "updates", done="definition")
                mig2.result = {
                    **(mig2.result or {}),
                    "final_parent": parent_snap,
                    "final_full_check": full,
                }
                await db.commit()
            return True
        if step == "updates":
            if not await updates.suspend(
                self.runtime,
                StackMigration,
                mid,
                node_id=origin,
                instance=old_portainer[0],
                stack_id=old_portainer[1],
                key=key,
                pause=self._pause,
            ):
                return await self._fail(mid, "updates_not_suspended", step="updates")
            return await self._go(mid, "stop", done="updates")
        if step == "stop":
            await self._new_child(
                mid,
                rm.TYPE_STACK_STOP,
                origin,
                {"stack_key": stack.key, "purpose": "relocate", "set_restart_policy_no": True},
            )
            return False
        if step == "final_copy":
            assert first_stop is not None
            left = int(max_down * 60 - (utcnow() - first_stop).total_seconds())
            if left <= 0:
                return await self._rollback(mid, "downtime_limit")
            await self._copy_child(
                mid,
                mode="final",
                parent_snapshot=str(state.get("final_parent") or ""),
                full_check=state.get("final_full_check"),
                limit_s=max(60, left),
            )
            return False
        if step == "data":
            if final is None:
                return await self._rollback(mid, "final_copy_failed")
            filled = set(mp.ledger_names(ledger, "volume", filled=True)) | set(
                mp.ledger_names(ledger, "bind", filled=True)
            )
            created = set(mp.ledger_names(ledger, "volume"))
            data_items = [
                {**it, "overwrite_nonempty": it["target"] in filled or it["target"] in created}
                for it in items
            ]
            if not data_items:
                return await self._go(mid, "address_probe", done="data")
            await self._new_child(
                mid,
                rm.TYPE_DATA,
                target,
                {"snapshot_id": final.data_snapshot_id, "items": data_items},
            )
            return False
        if step == "address_probe":
            queue = state.get("queue")
            if queue is None:
                source = facts.get("source") or {}
                drivers = {
                    str((n.get("spec") or {}).get("name")): str(
                        (n.get("spec") or {}).get("driver") or ""
                    )
                    for n in source.get("networks") or []
                }
                by_net: dict[str, list[str]] = {}
                for a in source.get("fixed_addresses") or []:
                    net = str(a.get("network"))
                    if a.get("ipv4") and drivers.get(net) in ("macvlan", "ipvlan"):
                        by_net.setdefault(net, []).append(str(a["ipv4"]))
                queue = [
                    {"network": n, "ipv4": sorted(set(v))[:64]} for n, v in sorted(by_net.items())
                ]
                await self._patch(mid, queue=queue)
            if not queue:
                return await self._go(mid, "recreate", done="address_probe")
            head, rest = queue[0], queue[1:]
            await self._patch(mid, queue=rest, head=head)
            await self._new_child(mid, m.TYPE_ADDRESS_PROBE, target, head)
            return False
        if step == "recreate":
            by_agent = routes.agent_starts(route, reason)
            if route == move.ROUTE and not by_agent:
                return await move.forward(self, mid)
            sure = await updates.surely_suspended(self.runtime, StackMigration, mid, self._pause)
            if not sure:
                why = "portainer_unavailable" if sure is None else "updates_not_suspended"
                return await self._rollback(mid, why)
            if route == "portainer":
                # Touched only once the create goes out (``_portainer_create``).
                return await self._portainer_create(mid)
            if final is None or not final.meta_snapshot_id:
                return await self._rollback(mid, "final_copy_meta")
            if by_agent:
                if not await move.hand_over(self, mid):
                    return False
            else:
                problem = await guard.old_stack_problem(self, mid, wait=m.ORIGIN_SILENT)
                if problem is not None:
                    return await self._rollback(mid, problem)
            # The rollback treats the arrival as touched unless the recreate's answer shows
            # it created nothing (``_recreate_created``).
            await self._patch(mid, arrival_touched=True)
            await self._new_child(
                mid,
                rm.TYPE_STACK_RECREATE,
                target,
                {
                    "meta_snapshot_id": final.meta_snapshot_id,
                    "source": routes.AGENT_DESCRIPTION if by_agent else route,
                    "pull": from_registry,
                    "health_timeout_s": health,
                },
            )
            return False
        if step == "health":
            await self._new_child(
                mid,
                rm.TYPE_STACK_START,
                target,
                {"stack_key": key, "mode": "check", "health_timeout_s": health},
            )
            return False
        if step == "switch":
            problem = await guard.old_stack_problem(
                self, mid, wait=m.REQUEST_INVENTORY, must_answer=False
            )
            if problem is not None:
                return await self._rollback(mid, problem)
            return await self._identity_switch(mid)
        if step == "close":
            return await self._switch_close(mid)
        return False

    async def _switch_done(self, mid: UUID, step: str, child: Operation) -> None:
        ok = child.status == OperationStatus.SUCCEEDED.value
        res = child.result or {}
        code = failure_code(res) if not ok else "none"
        cancelled = child.status == OperationStatus.CANCELLED.value
        restarted = (child.failure_reason or "") == "central_restarted"
        if step == "stop":
            held = bool(res.get("held", ok))
            if held:
                now = utcnow()
                async with self.runtime.session_factory() as db:
                    mig = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig is not None
                    hold_id = UUID(mp.hold_of(res, child.id))
                    stopped = [str(x) for x in res.get("stopped") or []]
                    if mig.stop_operation_id == hold_id:
                        # Stopped again under the same hold: what the first stop found
                        # running is still what a start has to start.
                        stopped = sorted({*stopped, *(mig.stopped_containers or [])})
                    mig.stop_operation_id = hold_id
                    mig.stopped_containers = stopped
                    mig.previous_policies = mp.policies_of(res)
                    mig.origin_was_running = bool(stopped)
                    mig.origin_action = "stopped" if stopped else "already_stopped"
                    # The node's time only when it lies within the stop's window on the
                    # central's clock (the downtime limit is counted by the central).
                    told = bm.ms_time(int(res.get("stopped_at_unix_ms") or 0))
                    sent = child.sent_at or now
                    mig.first_stop_at = told if told is not None and sent <= told <= now else now
                    mig.result = {**(mig.result or {}), "stopped": True}
                    if ok:
                        await self._goto(db, mig, "final_copy", done="stop")
                    await self._audit(db, "migration.origin_stopped", mig, operation=str(child.id))
                    await db.commit()
                if not ok:
                    # Held stopped, and yet not a success (cancelled as it ended, a lost
                    # journal write): the undo starts the stack again under that hold.
                    await self._rollback(mid, "cancelled" if cancelled else "origin_stop_failed")
                return
            earlier: Operation | None = None
            if code == "held" and child.parent_id is not None:
                async with self.runtime.session_factory() as db:
                    earlier = await guard.earlier_stop(db, child.parent_id, child.node_id, child.id)
            if ok or code == "closed_by_admin" or earlier is not None:
                # The stop's outcome stays unknown: the agent may hold the stack stopped with
                # its policy "no", and a RELOCATE hold never ends by itself (as stage 10's
                # ``stop_unknown``). Kept as a possible hold for "Start on the old node".
                # "Held" after an earlier stop of this switch: that one may have worked.
                possible = earlier.id if earlier is not None else child.id
                async with self.runtime.session_factory() as db:
                    mig = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig is not None
                    mig.stop_operation_id = possible
                    mig.origin_was_running = True
                    mig.result = {**(mig.result or {}), "stop_unknown": str(possible)}
                    await db.commit()
                await self._block(
                    mid,
                    "origin_stop_unknown",
                    step="stop",
                    alert="stop_outcome_unknown",
                )
                return
            down = back.down_containers(res)
            if down:
                # The agent starts again what it had stopped, and could not start all of it.
                async with self.runtime.session_factory() as db:
                    mig = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig is not None
                    mig.stopped_containers = [
                        str(ct.get("name")) for ct in res.get("containers") or []
                    ]
                    mig.origin_was_running = True
                    await db.commit()
                await self._block(
                    mid,
                    "origin_stop_failed",
                    step="stop",
                    alert="origin_not_healthy",
                    containers=down,
                )
                return
            reason = (
                "central_restarted"
                if restarted
                else ("cancelled" if cancelled else "origin_stop_failed")
            )
            await self._fail(mid, reason, step="stop")
            return
        if step == "final_copy":
            copy_id = await self._record_copy(child) if ok else None
            if copy_id is not None and not bool((res.get("copy") or {}).get("complete", True)):
                # Files could not be read (restic exit 3): the restore with ``--delete`` would
                # remove them on the new node, and the confirmation then the old volumes.
                await self._rollback(mid, "final_copy_incomplete")
                return
            if copy_id is None:
                if cancelled:
                    reason = "cancelled"
                elif failure_code(res.get("copy") or {}) == "downtime_limit" or "downtime" in code:
                    reason = "downtime_limit"
                else:
                    reason = "final_copy_failed"
                await self._rollback(mid, reason)
                return
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid, with_for_update=True)
                assert mig is not None
                mig.final_copy_id = copy_id
                if mig.recreate_route not in routes.IN_PORTAINER or routes.agent_starts(
                    mig.recreate_route, mig.route_reason
                ):
                    mig.phase = "waiting_meta"
                    mig.phase_until = utcnow() + m.FINAL_META_WAIT
                else:
                    await self._goto(db, mig, "data", done="final_copy")
                await db.commit()
            return
        if step == "data":
            if ok:
                await self._go(mid, "address_probe", done="data")
            else:
                await self._rollback(mid, "cancelled" if cancelled else "data_failed")
            return
        if step == "address_probe":
            answered = [a for a in res.get("answers") or [] if a.get("answered")]
            if not ok:
                await self._rollback(mid, "cancelled" if cancelled else "address_probe_failed")
            elif answered:
                await self._patch(mid, address_answers=[str(a.get("ipv4")) for a in answered])
                await self._rollback(mid, "address_in_use")
            return
        if step == "recreate":
            if ok:
                async with self.runtime.session_factory() as db:
                    mig = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig is not None
                    mig.recreated_key = str(res.get("stack_key") or mig.expected_key)
                    await self._goto(db, mig, "switch", done="recreate")
                    await self._set_step_named(db, mig, "health", StepState.DONE)
                    await db.commit()
                return
            reason = "not_healthy" if code == "not_healthy" else "recreate_failed"
            if await guard.created_nothing(self, child):
                await self._patch(mid, arrival_touched=False)
            await self._rollback(mid, reason)
            return
        if step == "health":
            if ok and res.get("healthy"):
                await self._go(mid, "switch", done="health")
            else:
                await self._rollback(mid, "not_healthy")

    @staticmethod
    def _recreate_created(child: Operation) -> bool:
        """Whether a recreate child may have created anything on the arrival node (stage 10
        rule): never sent, or refused before anything was made (``RECREATE_NOTHING_CODES``
        with no container listed), is False; any other outcome counts as created."""
        if child.type != rm.TYPE_STACK_RECREATE:
            return True
        if child.status == OperationStatus.SUCCEEDED.value:
            return True
        if child.sent_at is None:
            return False
        res = child.result or {}
        return bool(res.get("containers")) or failure_code(res) not in _RECREATE_NOTHING

    async def _set_step_named(
        self, db: AsyncSession, mig: StackMigration, name: str, state: StepState
    ) -> None:
        stretch = _uuid((mig.result or {}).get("stretch"))
        if stretch is not None:
            await self._set_step(db, stretch, name, state)

    async def _phase(self, mid: UUID, phase: str | None, until: datetime | None) -> bool:
        now = utcnow()
        if phase == "waiting_meta":
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid, with_for_update=True)
                assert mig is not None
                copy = await db.get(BackupCopy, mig.final_copy_id) if mig.final_copy_id else None
                if copy is not None and copy.status == CopyStatus.OK.value:
                    mig.phase = None
                    mig.phase_until = None
                    await self._goto(db, mig, "data", done="final_copy")
                    await db.commit()
                    return True
            if until is not None and now >= until:
                async with self.runtime.session_factory() as db:
                    mig = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig is not None
                    mig.phase = None
                    await db.commit()
                return await self._rollback(mid, "final_copy_meta")
            return False
        # waiting_portainer: the recreate (switch) or the old stack's delete (cleanup).
        await self._patch(mid, retry_now=False)
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            parent = await self._stretch(db, mig)
            type_ = parent.type if parent else ""
            moves = mig.recreate_route == move.ROUTE
        if until is not None and now >= until:
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid, with_for_update=True)
                assert mig is not None
                mig.phase = None
                await db.commit()
            if type_ == m.TYPE_SWITCH:
                return await self._rollback(mid, "portainer_unavailable")
            return await self._fail(mid, "portainer_unavailable", step="portainer")
        if type_ == m.TYPE_SWITCH:
            return await (move.forward(self, mid) if moves else self._portainer_create(mid))
        return await self._portainer_delete_old(mid)

    async def _wait_portainer(self, mid: UUID, wait: timedelta) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            if mig.phase != "waiting_portainer":
                mig.phase = "waiting_portainer"
                mig.phase_until = now + wait
            mig.result = {**(mig.result or {}), "retry_at": (now + m.PORTAINER_RETRY).isoformat()}
            await db.commit()
        return False

    async def portainer_retry(self, mid: UUID, confirm: Confirm | None = None) -> None:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if mig.phase != "waiting_portainer" and await updates.retry_now(db, mig):
                if confirm is not None:
                    await confirm(db, mig)
                await db.commit()
                self.spawn(self._put_back(mid))
                return
            if mig.phase != "waiting_portainer":
                raise MigrationRefusedError("nothing waits for Portainer", code="wrong_state")
            if confirm is not None:
                await confirm(db, mig)
                await db.commit()
        await self._patch(mid, retry_now=True, retry_at=None)
        self.spawn(self.advance(mid))

    async def _settle(
        self,
        access: Any,
        endpoint: int,
        name: str,
        stack_id: int | None,
        limit: timedelta,
        *,
        sent_at: datetime | None = None,
        trust_after: timedelta | None = None,
    ) -> str:
        """Stage 10's wait for a stack Portainer may still deploy (shared function)."""
        from ferryway_central.portainer.settle import settle_stack

        def check() -> None:
            if self._closing:
                raise _ClosingError

        return await settle_stack(
            self.runtime.portainer,
            access,
            endpoint,
            name,
            stack_id,
            limit,
            sent_at=sent_at,
            trust_after=trust_after,
            check=check,
        )

    @staticmethod
    def _portainer_name(mig: StackMigration) -> str:
        """The name of the Portainer stack this migration creates on the arrival environment
        (stored when the create goes out; before, the project name of the key)."""
        name = (mig.result or {}).get("portainer_name")
        if name:
            return str(name)
        key = mig.recreated_key or mig.expected_key or ""
        return (key.split(":", 1)[1] if ":" in key else key).lower()

    async def _arrival_settled(self, mid: UUID, *, now_only: bool = False) -> str:
        """Before anything is stopped, removed or started after a create sent to Portainer:
        a stack Portainer still deploys would start after the stop found nothing, and run on
        both nodes once the old one is started again (stage 10 ``_arrival_settled``).
        ``deployed``, ``failed``, ``absent``, ``unknown``; ``deployed`` when no create went
        out. ``now_only`` (an API request): one read, no wait; a stack not found by name
        counts as absent only once Portainer had the time to store the create."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            sent_at = mig.portainer_create_sent_at
            if mig.recreate_route not in routes.IN_PORTAINER or sent_at is None:
                return "deployed"
            moves = mig.recreate_route == move.ROUTE
            stack = await db.get(Stack, mig.stack_id)
            found = await self._portainer_of(db, mig.target_node_id)
            created, name = mig.portainer_stack_id_created, self._portainer_name(mig)
            elsewhere = await arrival.other_instance(
                db, mig.target_node_id, arrival.arrival_instance(mig)
            )
        if moves:
            return await move.settled(self, mid, now_only=now_only)
        health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
        wait = rm.portainer_deploy_wait(health)
        if elsewhere:
            # The Portainer that got the create cannot be asked, and the one the node has now
            # knows nothing of it: only the time a deploy can take tells.
            return "absent" if utcnow() - sent_at >= wait else "unknown"
        if found is None:
            return "unknown"
        access, endpoint = found
        if now_only:
            return await self._settle(
                access, endpoint, name, created, timedelta(0), sent_at=sent_at, trust_after=wait
            )
        return await self._settle(access, endpoint, name, created, wait, sent_at=sent_at)

    async def _portainer_create(self, mid: UUID) -> bool:
        """C4 on the Portainer route: the old stack's definition, created as a string stack
        on the arrival environment, then the wait while Portainer deploys it (2.45 answers
        the create first). A lost answer is adopted by name; a second create goes out only
        once Portainer surely stored none (``portainer_deploy_wait`` after the first)."""
        from ferryway_central.portainer.client import PortainerError

        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            stack = await db.get(Stack, mig.stack_id)
            found = await self._portainer_of(db, mig.target_node_id)
            final = await db.get(BackupCopy, mig.final_copy_id) if mig.final_copy_id else None
            bundle = await self._version_bundle(db, final.definition_version_id if final else None)
            bundle = bundle or await self._bundle(db, mig.stack_id)
            sent_at = mig.portainer_create_sent_at
            from_registry = self._from_registry(mig)
            node = await db.get(Node, mig.target_node_id)
            inst_id = node.portainer_instance_id if node else None
        possible, _why, body = rplan.portainer_route(bundle, stack.kind if stack else "compose")
        del bundle
        if found is None or body is None or not possible or self.runtime.portainer is None:
            return await self._rollback(mid, "recreate_failed")
        access, endpoint = found
        name = str(body["name"])
        health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
        wait = rm.portainer_deploy_wait(health)
        sent_now = False
        try:
            async with self.runtime.portainer.client(access) as client:
                existing = [s for s in await client.stacks(endpoint) if s.name == name]
            if existing and sent_at is None:
                # Someone else's stack holds the name: nothing of this run is there.
                del body
                return await self._rollback(mid, "recreate_failed")
            if not existing and sent_at is not None:
                # An earlier create's answer was lost: Portainer may not list it yet.
                settled = await self._settle(access, endpoint, name, None, wait, sent_at=sent_at)
                if settled == "unknown":
                    del body
                    return await self._block(
                        mid,
                        "portainer_deploy_unknown",
                        step="recreate",
                        alert="portainer_deploy_unknown",
                        portainer_error="deploy_unknown",
                    )
                if settled != "absent":
                    del body
                    return True  # listed now: the next pass adopts it
            if existing:
                created = existing[0].id
            else:
                problem = await guard.old_stack_problem(self, mid, wait=m.ORIGIN_SILENT)
                if problem is not None:
                    del body
                    return await self._rollback(mid, problem)
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    mig2.portainer_create_sent_at = utcnow()
                    mig2.result = {
                        **(mig2.result or {}),
                        "arrival_touched": True,
                        "portainer_name": name,
                        "portainer_instance_id": str(inst_id) if inst_id else None,
                    }
                    await db.commit()
                sent_now = True
                async with self.runtime.portainer.client(access) as client:
                    created = await client.create_standalone_string_stack(
                        endpoint,
                        name,
                        body["file"] if from_registry else routes.without_downloads(body["file"]),
                        body["env"],
                    )
        except PortainerError as err:
            del body
            if err.code == "conflict" and sent_now and sent_at is None:
                # The first create of this run was refused: Portainer made nothing for it.
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    mig2.portainer_create_sent_at = None
                    mig2.result = {**(mig2.result or {}), "arrival_touched": False}
                    await db.commit()
                return await self._rollback(mid, "recreate_failed")
            if err.code in NO_ANSWER:
                return await self._wait_portainer(mid, m.PORTAINER_SWITCH_WAIT)
            return await self._rollback(mid, "recreate_failed")
        del body
        async with self.runtime.session_factory() as db:
            mig2 = await db.get(StackMigration, mid, with_for_update=True)
            assert mig2 is not None
            mig2.portainer_stack_id_created = int(created)
            mig2.phase = None
            mig2.phase_until = None
            mig2.arrival_objects = mp.ledger_add(
                mig2.arrival_objects,
                "portainer_stack",
                name,
                created=True,
                filled=False,
                at=utcnow(),
                instance=str(inst_id) if inst_id else None,
            )
            mig2.result = {
                **(mig2.result or {}),
                "arrival_touched": True,
                "portainer_name": name,
                "portainer_instance_id": str(inst_id) if inst_id else None,
            }
            await db.commit()
        settled = await self._settle(access, endpoint, name, int(created), wait)
        if settled == "unknown":
            # Still deploying, or not answering: Portainer may yet start the stack on the
            # arrival node, so the old node is not started again (the admin decides).
            return await self._block(
                mid,
                "portainer_deploy_unknown",
                step="recreate",
                alert="portainer_deploy_unknown",
                portainer_error="deploy_unknown",
            )
        if settled != "deployed":
            await self._patch(mid, portainer_error="deploy")
            return await self._rollback(mid, "recreate_failed")
        async with self.runtime.session_factory() as db:
            mig2 = await db.get(StackMigration, mid, with_for_update=True)
            assert mig2 is not None
            await self._goto(db, mig2, "health", done="recreate")
            await db.commit()
        return True

    async def _created_on(
        self, db: AsyncSession, mig: StackMigration
    ) -> tuple[UUID | None, int | None]:
        """Portainer instance and id of the stack on the new node: the one this migration
        created, or the old one, moved."""
        if mig.recreate_route == move.ROUTE:
            return mig.origin_portainer_instance_id, mig.origin_portainer_stack_id
        if mig.recreate_route != "portainer" or mig.portainer_stack_id_created is None:
            return None, None
        node = await db.get(Node, mig.target_node_id)
        return node.portainer_instance_id if node else None, mig.portainer_stack_id_created

    async def _move_identity(
        self,
        db: AsyncSession,
        mig: StackMigration,
        stack: Stack,
        *,
        node_id: UUID,
        key: str,
        portainer: tuple[UUID | None, int | None],
        operation_id: UUID | None,
        reason: str,
        now: datetime,
        left_unreachable: bool = False,
    ) -> None:
        """The stack's row moves to ``node_id`` in the caller's transaction, with what belongs
        to it: the claim of this migration there is closed, the key it leaves becomes a
        ``remnant`` (found running, it is stopped), waiting backups follow the stack."""
        old_node, old_key = stack.node_id, stack.key
        for claim in await db.scalars(
            select(StackKeyClaim).where(
                StackKeyClaim.migration_id == mig.id,
                StackKeyClaim.node_id == node_id,
                StackKeyClaim.closed_at.is_(None),
            )
        ):
            claim.closed_at, claim.closed_reason = now, "switched"
        stack.node_id, stack.key = node_id, key
        stack.status = StackStatus.PRESENT.value
        stack.portainer_instance_id, stack.portainer_stack_id = portainer
        if portainer[1] is not None:
            stack.kind = StackKind.PORTAINER.value
        elif stack.kind == StackKind.PORTAINER.value:
            # A node outside Portainer is never matched again: nothing else would say it.
            stack.kind = StackKind.COMPOSE.value
        db.add(
            StackNodeHistory(
                stack_id=stack.id,
                from_node_id=old_node,
                to_node_id=node_id,
                at=now,
                operation_id=operation_id,
                reason=reason,
                created_at=now,
            )
        )
        await db.flush()
        db.add(
            StackKeyClaim(
                node_id=old_node,
                key=old_key,
                stack_id=stack.id,
                kind=ClaimKind.REMNANT.value,
                migration_id=mig.id,
                origin_unreachable=left_unreachable,
                created_at=now,
            )
        )
        await db.execute(
            update(Operation)
            .where(
                Operation.stack_id == stack.id,
                Operation.node_id == old_node,
                Operation.status == OperationStatus.PENDING.value,
                Operation.parent_id.is_(None),
                Operation.type == bm.TYPE_BACKUP,
            )
            .values(node_id=node_id)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(Component)
            .where(Component.stack_id == stack.id)
            .values(present=False)
            .execution_options(synchronize_session=False)
        )
        await audit.record(
            db,
            action="stack.node_change",
            target=f"stack:{stack.id}",
            detail={
                "from_node": str(old_node),
                "to_node": str(node_id),
                "reason": reason,
                "migration": str(mig.id),
            },
        )

    async def _identity_switch(self, mid: UUID) -> bool:
        """C6, one transaction (stage 10 point 14 with reason ``migration``)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            stack = await db.get(Stack, mig.stack_id, with_for_update=True)
            assert stack is not None
            await self._move_identity(
                db,
                mig,
                stack,
                node_id=mig.target_node_id,
                key=mig.recreated_key or mig.expected_key or stack.key,
                portainer=await self._created_on(db, mig),
                operation_id=mig.switch_operation_id,
                reason="migration",
                now=now,
            )
            mig.switched_at = now
            mig.state = S.PENDING_CONFIRMATION.value
            if mig.first_stop_at is not None:
                mig.downtime_ms = int((now - mig.first_stop_at).total_seconds() * 1000)
            await self._goto(db, mig, "close", done="switch")
            await db.commit()
        if self.runtime.catalog is not None:
            with contextlib.suppress(Exception):
                self.runtime.catalog.notify_config_change()
        return True

    async def _switch_close(self, mid: UUID) -> bool:
        ops = self.runtime.ops
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            target, origin, stack_id = mig.target_node_id, mig.origin_node_id, mig.stack_id
            facts = (mig.preflight or {}).get("facts") or {}
            bundle = await self._bundle(db, stack_id)
        ports = _ports(rplan.description(bundle)) if bundle else []
        del bundle
        if ops is not None:
            for node_id in (target, origin):
                with contextlib.suppress(Exception):
                    await ops.request_inventory(node_id, SYSTEM)
            with contextlib.suppress(Exception):
                await ops.request_definition_read(stack_id, SYSTEM)
        addresses = {}
        for role, node_id in (("old_address", origin), ("new_address", target)):
            addresses[role] = await self._public_address(node_id)
        reminder = mp.reminder(
            old_address=addresses["old_address"],
            new_address=addresses["new_address"],
            ports=ports,
            fixed=(facts.get("source") or {}).get("fixed_addresses") or [],
        )
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            mig.result = {**(mig.result or {}), "addresses": reminder, "arrival_healthy": True}
            await self._end(
                db, mig, parent, OperationStatus.SUCCEEDED, None, S.PENDING_CONFIRMATION.value
            )
            await self._audit(db, "migration.switched", mig, downtime_ms=mig.downtime_ms)
            await db.commit()
        return False

    async def _public_address(self, node_id: UUID) -> str | None:
        from ferryway_central.portainer.client import PortainerError

        async with self.runtime.session_factory() as db:
            found = await self._portainer_of(db, node_id)
        if found is None or self.runtime.portainer is None:
            return None
        access, endpoint = found
        try:
            async with self.runtime.portainer.client(access) as client:
                return await client.endpoint_public_address(endpoint) or None
        except (PortainerError, Exception):
            return None

    # --- rollback (design point 22) ---------------------------------------------------------

    async def _rollback(self, mid: UUID, reason: str) -> bool:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            bag = dict(mig.result or {})
            touched = bool(bag.get("arrival_touched"))
            begun = mig.recreate_route == move.ROUTE and bool((bag.get("move") or {}).get("begun"))
            bag["rollback"] = {
                "reason": reason,
                "step": mig.step,
                "phase": "arrival_stop" if touched else "record" if begun else "origin_start",
            }
            # Decided while a step waited: the wait is over, or the next pass takes it up again.
            mig.phase = mig.phase_until = None
            bag["current"] = None
            mig.result = bag
            mig.failure_step = mig.step
            mig.failure_reason = reason
            mig.state = S.ROLLING_BACK.value
            await self._goto(db, mig, "rollback")
            await db.commit()
        return True

    async def _arrival_busy(self, mid: UUID, target: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            return await self._arrival_busy_in(db, mid, target)

    async def _arrival_busy_in(self, db: AsyncSession, mid: UUID, target: UUID) -> bool:
        return bool(
            await db.scalar(
                select(Operation.id).where(
                    Operation.migration_id == mid,
                    Operation.node_id == target,
                    Operation.type.in_(m.CHILD_TYPES),
                    Operation.status.in_(IN_FLIGHT),
                )
            )
        )

    async def _rollback_next(self, mid: UUID) -> bool:
        from ferryway_central.portainer.client import PortainerError

        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            rb = dict((mig.result or {}).get("rollback") or {})
            stack = await db.get(Stack, mig.stack_id)
            key = mig.recreated_key or mig.expected_key or ""
            target, origin = mig.target_node_id, mig.origin_node_id
            created = mig.portainer_stack_id_created
            route = mig.recreate_route
            sent = mig.portainer_create_sent_at is not None
            name = self._portainer_name(mig)
            health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
        phase = rb.get("phase")
        if phase == "arrival_stop":
            if (
                route in routes.IN_PORTAINER
                and sent
                and await self._arrival_settled(mid) == "unknown"
            ):
                # Portainer may still deploy the stack there: the stop would find nothing and
                # the stack would then run on both nodes. Blocked; the admin decides.
                await self._patch(mid, portainer_error="deploy_unknown")
                await self._rollback_blocked(mid, "portainer_deploying")
                return False
            if route == move.ROUTE:
                await move.quiet(self, mid)
            await self._new_child(
                mid,
                rm.TYPE_STACK_STOP,
                target,
                {
                    "stack_key": key,
                    "purpose": "relocate",
                    "set_restart_policy_no": True,
                    # A stop that fails starts nothing again there: the old node may be started
                    # when this one is lost, and both would run the stack.
                    "keep_stopped": True,
                    "rollback": True,
                },
            )
            return False
        if phase == "remove":
            if route == "portainer" and not rb.get("portainer_done"):
                async with self.runtime.session_factory() as db:
                    found = await self._portainer_of(db, target)
                    mig = await db.get(StackMigration, mid)
                    assert mig is not None
                    elsewhere = await arrival.other_instance(
                        db, target, arrival.arrival_instance(mig)
                    )
                left: list[str] = []
                if not sent and created is None:
                    pass  # no create of this run went out: a stack of that name is not ours
                elif elsewhere:
                    left.append(f"portainer_stack:{arrival.OTHER_INSTANCE}")
                elif found is None or self.runtime.portainer is None:
                    left.append("portainer_stack:unreachable")
                else:
                    access, endpoint = found
                    try:
                        async with self.runtime.portainer.client(access) as client:
                            await arrival.delete_stack(client, endpoint, created, name)
                    except PortainerError as err:
                        left.append(f"portainer_stack:{err.code}")
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    if not left:
                        mig2.arrival_objects = [
                            e
                            for e in mig2.arrival_objects or []
                            if e.get("kind") != "portainer_stack"
                        ]
                        mig2.portainer_stack_id_created = None
                    # Then ``stack.remove`` with the arrival stop's hold, as on the agent
                    # route: it removes what the DELETE left and prunes the hold, which would
                    # otherwise keep refusing backups of the stack once a later switch
                    # recreates it on this node (found by the e2e migration test).
                    mig2.result = {
                        **(mig2.result or {}),
                        "rollback": {**rb, "portainer_done": True},
                        "rollback_left": left,
                    }
                    await db.commit()
                return True
            await self._new_child(
                mid,
                m.TYPE_STACK_REMOVE,
                target,
                {
                    "stack_key": key,
                    "hold_operation_id": str(rb.get("arrival_stop") or ""),
                    "volumes": [],
                    "rollback": True,
                },
            )
            return False
        if phase == "record":
            why = await move.rollback_record(self, mid)
            if why is not None:
                await self._rollback_blocked(mid, why)
                return False
            await self._patch(mid, rollback={**rb, "phase": "origin_start"})
            return True
        if phase == "origin_start":
            if await self._arrival_busy(mid, target):
                return False  # the gate: nothing of the arrival node may still be in flight
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid)
                assert mig is not None
                hold_id = mig.stop_operation_id
                policies = mig.previous_policies or []
                stopped = mig.stopped_containers or []
                okey = mig.expected_key
                if hold_id is not None:
                    # It may wait for the old node for hours: the new one is free meanwhile.
                    parent = await self._stretch(db, mig)
                    assert parent is not None
                    await locks.release(db, parent.id, LockResource.NODE, target)
                    await db.commit()
            if hold_id is None:
                return await self._rollback_finish(mid, healthy=True)
            await self._new_child(
                mid,
                rm.TYPE_STACK_START,
                origin,
                {
                    "stack_key": okey,
                    "mode": "held",
                    "hold_operation_id": str(hold_id),
                    "restore_restart_policy": True,
                    "policies": policies,
                    "containers": stopped,
                    "health_timeout_s": health,
                    "rollback": True,
                    **self._patient("origin_waiting"),
                },
            )
            return False
        return await self._rollback_finish(mid, healthy=True)

    async def _rollback_done(self, mid: UUID, child: Operation) -> None:
        ok = child.status == OperationStatus.SUCCEEDED.value
        res = child.result or {}
        code = failure_code(res) if not ok else "none"
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            rb = dict((mig.result or {}).get("rollback") or {})
        phase = rb.get("phase")
        if phase == "arrival_stop":
            if ok or code == "stack_unknown":
                await self._patch(
                    mid,
                    rollback={
                        **rb,
                        "phase": "remove",
                        "arrival_stop": mp.hold_of(res, child.id),
                    },
                )
                async with self.runtime.session_factory() as db:
                    mig2 = await db.get(StackMigration, mid, with_for_update=True)
                    assert mig2 is not None
                    mig2.arrival_stop_id = child.id
                    await db.commit()
                return
            await self._rollback_blocked(mid, "arrival_stop_failed")
            return
        if phase == "remove":
            async with self.runtime.session_factory() as db:
                mig = await db.get(StackMigration, mid)
                assert mig is not None
                before = list((mig.result or {}).get("rollback_left") or [])
            left = (before if rb.get("portainer_done") else []) + ([] if ok else [f"stack:{code}"])
            if code == "running" or any(x.startswith("portainer_stack:") for x in left):
                # Something of the stack still runs on the new node, or its Portainer stack
                # stays there (a start or redeploy in Portainer would run it on both nodes):
                # the old node is not started (the admin decides). The phase that starts it is
                # never stored: a crash here must not find it.
                await self._patch(mid, rollback_left=left)
                await self._rollback_blocked(
                    mid, "arrival_running" if code == "running" else "portainer_stack_left"
                )
                return
            after = "record" if mig.recreate_route == move.ROUTE else "origin_start"
            await self._patch(mid, rollback={**rb, "phase": after}, rollback_left=left)
            return
        if phase == "origin_start":
            healthy = ok and bool(res.get("healthy"))
            await self._rollback_finish(
                mid, healthy=healthy, containers=res.get("containers") or []
            )

    async def _rollback_blocked(self, mid: UUID, why: str) -> None:
        """``why`` (``MigrationDetail.blocked_by``): what may still run, or start, on the new
        node."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            rb = (mig.result or {}).get("rollback") or {}
            reason = str(rb.get("reason") or "")
            step = str(rb.get("step") or "rollback")
        code = "portainer_deploy_unknown" if why == "portainer_deploying" else "rollback_blocked"
        await self._block(mid, code, step=step, alert=code, first_failure=reason, blocked_by=why)

    async def _block(
        self,
        mid: UUID,
        reason: str,
        *,
        step: str,
        alert: str,
        containers: list[str] | None = None,
        **bag: Any,
    ) -> bool:
        """The switch ends ``rollback_failed``: nothing is started on the old node because the
        stack might run (or start later) on the new one, or its stop's outcome is unknown.
        "Start on the old node anyway" (and "Retry the stop on the new node") decide."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            await self._end(
                db,
                mig,
                parent,
                OperationStatus.FAILED,
                reason,
                S.ROLLBACK_FAILED.value,
                step=step,
            )
            mig.result = {**(mig.result or {}), **bag}
            ref = await self._ref(db, mig, mig.origin_node_id)
            await self._audit(db, "migration.rollback_blocked", mig, reason=reason)
            await db.commit()
        await self._alerts().stack_not_restarted(ref, containers or [], alert)
        return False

    @staticmethod
    def _blocked_by(mig: StackMigration) -> str | None:
        """Why the old stack was not started, in ``rollback_failed``. A stop on the new node that
        was repeated and worked settles what ran there, not what Portainer may start nor what
        happened on the old node."""
        bag = mig.result or {}
        if mig.state != S.ROLLBACK_FAILED.value:
            return None
        why: str | None = {
            "origin_stop_unknown": "origin_stop_unknown",
            "origin_stop_failed": "origin_stop_failed",
            "portainer_deploy_unknown": "portainer_deploying",
        }.get(mig.failure_reason or "", bag.get("blocked_by"))
        if bag.get("arrival_stopped") and why in ("arrival_running", "arrival_stop_failed"):
            return None
        return why

    async def _rollback_finish(
        self, mid: UUID, *, healthy: bool, containers: list[Any] | None = None
    ) -> bool:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            rb = dict((mig.result or {}).get("rollback") or {})
            reason = str(rb.get("reason") or "failed")
            step = str(rb.get("step") or "rollback")
            await self._end(
                db, mig, parent, OperationStatus.FAILED, reason, S.ROLLED_BACK.value, step=step
            )
            mig.stop_operation_id = None if healthy else mig.stop_operation_id
            mig.result = {
                **(mig.result or {}),
                "rollback": None,
                "arrival_touched": False,
                "stopped": False,
                "was_rolled_back": True,
                "origin_healthy": healthy,
                "after_checks": S.ROLLED_BACK.value,
            }
            mig.recreated_key = None
            mig.portainer_create_sent_at = None
            await self._audit(db, "migration.rolled_back", mig, reason=reason, step=step)
            ref = await self._ref(db, mig, mig.origin_node_id)
            was_running = bool(mig.origin_was_running)
            await db.commit()
        alerts = self._alerts()
        if healthy:
            # "The stack runs on {node} again": only when it does (or never ran).
            await alerts.rolled_back(ref, reason)
        if not healthy and was_running:
            down = [
                f"{c.get('name')}: {c.get('status') or 'unknown'}/{c.get('health') or '-'}"
                for c in containers or []
                if not c.get("up")
            ]
            await alerts.stack_not_restarted(ref, down, "origin_not_healthy")
        return False

    def _alerts(self) -> Any:
        return self.runtime.migration_alerts

    # --- phase D: cleanup -------------------------------------------------------------------

    async def _cleanup_next(self, mid: UUID, step: str) -> bool:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            origin = mig.origin_node_id
            key = mig.expected_key or ""
            hold_id = mig.stop_operation_id
            volumes = [i["source"] for i in mig.items if i["kind"] == "volume"]
        if step == "portainer":
            return await self._portainer_delete_old(mid)
        if step == "remove":
            await self._new_child(
                mid,
                m.TYPE_STACK_REMOVE,
                origin,
                {
                    "stack_key": key,
                    "hold_operation_id": str(hold_id or ""),
                    "volumes": volumes,
                    "remove_project_networks": True,
                },
            )
            return False
        if step == "close":
            return await self._cleanup_close(mid)
        return False

    async def _portainer_delete_old(self, mid: UUID) -> bool:
        from ferryway_central.portainer.client import PortainerError

        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            stack_id = mig.origin_portainer_stack_id
            key = mig.expected_key or ""
            project = key.split(":", 1)[1] if ":" in key else key
            found = (
                await self._portainer_of(db, mig.origin_node_id) if stack_id is not None else None
            )
            elsewhere = await arrival.other_instance(
                db, mig.origin_node_id, mig.origin_portainer_instance_id
            )
            moves = mig.recreate_route == move.ROUTE
        if stack_id is None or moves:
            # Moved: that Portainer stack is the one that runs on the new node.
            return await self._go(mid, "remove", done="portainer")
        if elsewhere:
            async with self.runtime.session_factory() as db:
                mig2 = await db.get(StackMigration, mid, with_for_update=True)
                assert mig2 is not None
                mig2.removed = {
                    **(mig2.removed or {}),
                    "elsewhere": [
                        {
                            "kind": "portainer_stack",
                            "name": project,
                            "reason": arrival.OTHER_INSTANCE,
                        }
                    ],
                }
                await self._goto(db, mig2, "remove", done="portainer")
                await db.commit()
            return True
        if found is None or self.runtime.portainer is None:
            return await self._wait_portainer(mid, m.PORTAINER_CLEANUP_WAIT)
        access, endpoint = found
        try:
            async with self.runtime.portainer.client(access) as client:
                await arrival.delete_stack(client, endpoint, stack_id, project)
        except PortainerError as err:
            if err.code in NO_ANSWER:
                return await self._wait_portainer(mid, m.PORTAINER_CLEANUP_WAIT)
            return await self._fail(mid, arrival.refusal(err), step="portainer")
        async with self.runtime.session_factory() as db:
            mig2 = await db.get(StackMigration, mid, with_for_update=True)
            assert mig2 is not None
            mig2.phase = None
            mig2.phase_until = None
            mig2.removed = {**(mig2.removed or {}), "portainer_stack": True}
            await self._goto(db, mig2, "remove", done="portainer")
            await db.commit()
        return True

    async def _cleanup_done(self, mid: UUID, step: str, child: Operation) -> None:
        ok = child.status == OperationStatus.SUCCEEDED.value
        res = child.result or {}
        if step != "remove":
            return
        objects = [
            {k: str(o.get(k) or "") for k in ("kind", "name", "state", "reason")}
            for o in res.get("objects") or []
        ]
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            before = (mig.removed or {}).get("objects")
            mig.removed = {**(mig.removed or {}), "objects": left.merged(before, objects)}
            if ok:
                await self._goto(db, mig, "close", done="remove")
            await db.commit()
        if not ok:
            reason = "failed"
            if failure_code(res) == "running":
                reason = "remnant_running"
            elif any(o["reason"] == "remove_failed" for o in objects):
                reason = "remove_failed"
            await self._fail(mid, reason, step="remove")

    async def _cleanup_close(self, mid: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            parent = await self._stretch(db, mig)
            assert parent is not None
            for claim in await db.scalars(
                select(StackKeyClaim).where(
                    StackKeyClaim.migration_id == mig.id,
                    StackKeyClaim.node_id == mig.origin_node_id,
                    StackKeyClaim.closed_at.is_(None),
                )
            ):
                claim.closed_at, claim.closed_reason = now, "removed"
            # The definition the stack had there: the latest one may be the new node's.
            old = ((mig.result or {}).get("precopy") or {}).get("definition_version_id")
            bundle = await self._version_bundle(db, _uuid(old)) or await self._bundle(
                db, mig.stack_id
            )
            kept = left.kept(mig, left.compose_folder(bundle))
            del bundle
            mig.removed = {**(mig.removed or {}), "kept": kept}
            await self._end(db, mig, parent, OperationStatus.SUCCEEDED, None, S.CLOSED.value)
            await self._audit(
                db,
                "migration.removed",
                mig,
                removed=[
                    o["name"]
                    for o in (mig.removed or {}).get("objects") or []
                    if o.get("state") == "removed"
                ],
            )
            await db.commit()
        if self.runtime.catalog is not None:
            with contextlib.suppress(Exception):
                self.runtime.catalog.notify_config_change()
        await self._forget_after_final()
        return False

    # --- actions ----------------------------------------------------------------------------

    async def confirm(
        self,
        mid: UUID,
        user: str,
        *,
        confirm: Confirm,
    ) -> UUID:
        """Phase D (design point 24): gates, then ``confirmed_at`` in the accepting transaction
        before the cleanup stretch exists (M8)."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if mig.state != S.PENDING_CONFIRMATION.value:
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            if await self.runtime.recovery_hold.held(db):
                raise MigrationRefusedError(hold.MESSAGE, code="recovery_hold")
            if await db.scalar(
                select(Operation.id).where(
                    Operation.migration_id == mid, Operation.status == OperationStatus.UNKNOWN.value
                )
            ):
                raise MigrationRefusedError(
                    "the outcome of a step is unknown", code="outcome_unknown"
                )
            target, origin, key = mig.target_node_id, mig.origin_node_id, mig.expected_key
            stack = await db.get(Stack, mig.stack_id)
            new_key = stack.key if stack else key
        if not await self._fresh_inventory(target, m.REQUEST_INVENTORY):
            raise MigrationRefusedError("the new node did not answer", code="arrival_not_running")
        async with self.runtime.session_factory() as db:
            inv = await self._inventory(db, target)
        here = next((s for s in inv.get("stacks") or [] if s.get("key") == new_key), None)
        if not await self._runs_well(mid, target, str(new_key), here):
            raise MigrationRefusedError(
                "the stack does not run on the new node", code="arrival_not_running"
            )
        if self._connected(origin) and await self._fresh_inventory(origin, m.REQUEST_INVENTORY):
            async with self.runtime.session_factory() as db:
                inv = await self._inventory(db, origin)
            old = next((s for s in inv.get("stacks") or [] if s.get("key") == key), None)
            if old is not None and any(
                str(c.get("state")) == "running" for c in old.get("containers") or []
            ):
                raise MigrationRefusedError(
                    "the old stack runs on the old node", code="remnant_running"
                )

        async def accepted(db: AsyncSession, row: StackMigration) -> None:
            row.confirmed_at, row.confirmed_by = utcnow(), user
            await confirm(db, row)

        op_id = await self.start_stretch(mid, m.TYPE_CLEANUP, user, confirm=accepted)
        if self.runtime.catalog is not None:
            # The confirmation is a configuration change: the catalog copy follows (stage 11).
            with contextlib.suppress(Exception):
                self.runtime.catalog.notify_config_change()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            assert mig is not None
            ref = await self._ref(db, mig, mig.target_node_id)
        await self._alerts().settled(ref)
        return op_id

    async def _runs_well(
        self, mid: UUID, node_id: UUID, key: str, found: dict[str, Any] | None
    ) -> bool:
        """The stack is up on the new node, by the agent's rule: every container runs (and is
        healthy), or is a run-once one that ended with exit code 0. The inventory has no exit
        code: with a container that may be one of those the node is asked, as the switch's step
        ``health`` does (``stack.start`` in ``check`` mode starts nothing)."""
        containers = [
            ct
            for ct in (found or {}).get("containers") or []
            if not (ct.get("compose") or {}).get("oneoff")
        ]
        done = [
            ct
            for ct in containers
            if str(ct.get("state")) == "exited"
            and str(ct.get("restart_policy") or "no") in ("no", "on-failure")
        ]
        up = [
            ct
            for ct in containers
            if str(ct.get("state")) == "running"
            and str(ct.get("health") or "healthy") in ("healthy", "", "none")
        ]
        if not up or len(up) + len(done) != len(containers):
            return False
        if not done:
            return True
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                return False
            op = await self.create_child(
                db,
                type_=rm.TYPE_STACK_START,
                node_id=node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=SYSTEM,
                params={
                    "stack_key": key,
                    "mode": "check",
                    "health_timeout_s": int(m.CONFIRM_HEALTH.total_seconds()),
                },
                now=utcnow(),
                migration_id=mid,
            )
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        if await self._wait_op(op_id, m.REQUEST_INVENTORY) is None:
            await self.cancel_child(op_id)  # not sent yet: a busy node; it never starts anything
            return False
        async with self.runtime.session_factory() as db:
            ended = await db.get(Operation, op_id)
        return (
            ended is not None
            and ended.status == OperationStatus.SUCCEEDED.value
            and bool((ended.result or {}).get("healthy"))
        )

    async def retry_cleanup(self, mid: UUID, user: str, confirm: Confirm | None = None) -> UUID:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if mig.state != S.CLEANING.value or not (mig.result or {}).get("cleanup_failed"):
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
        return await self.start_stretch(mid, m.TYPE_CLEANUP, user, confirm=confirm)

    async def cancel(self, mid: UUID, confirm: Confirm | None = None) -> None:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            flags = await self._flags(db, mig, admin=True)
            if not flags["cancel"]:
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            parent = await self._stretch(db, mig)
            running = parent is not None and parent.status not in FINAL
            if not running:
                checks = list(
                    await db.scalars(
                        select(Operation.id).where(
                            Operation.migration_id == mid,
                            Operation.parent_id.is_(None),
                            Operation.type.in_(m.CHILD_TYPES),
                            Operation.status.in_(ACTIVE),
                        )
                    )
                )
                mig.state = S.CANCELLED.value
                mig.failure_reason = "cancelled"
                mig.updated_at = now
                await self._settle_final(db, mig, now)
                if confirm is not None:
                    await confirm(db, mig)
                await db.commit()
                for op_id in checks:
                    await self.cancel_child(op_id)
                await self._forget_after_final()
                return
            assert parent is not None
            parent.cancel_requested_at = parent.cancel_requested_at or now
            if confirm is not None:
                await confirm(db, mig)
            if parent.status == OperationStatus.PENDING.value:
                state = (
                    S.CANCELLED.value
                    if parent.type == m.TYPE_PRECOPY
                    else self._back_state(mig, parent.type)
                )
                await self._end(db, mig, parent, OperationStatus.CANCELLED, "cancelled", state)
                if parent.type != m.TYPE_PRECOPY:
                    mig.state = state
            await db.commit()
        await self._forget_after_final()
        self.spawn(self.advance(mid))

    async def close_without_cleanup(
        self,
        mid: UUID,
        user: str,
        *,
        confirm: Confirm,
    ) -> None:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if not (await self._flags(db, mig, admin=True))["close"]:
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            parent = await self._stretch(db, mig)
            if parent is not None and parent.status not in FINAL:
                await self._end(
                    db,
                    mig,
                    parent,
                    OperationStatus.CANCELLED,
                    "closed_without_cleanup",
                    S.CLOSED.value,
                )
            mig.state = S.CLOSED.value
            mig.confirmed_at = mig.confirmed_at or now
            mig.confirmed_by = mig.confirmed_by or user
            await self._settle_final(db, mig, now)
            await confirm(db, mig)
            ref = await self._ref(db, mig, mig.target_node_id)
            await db.commit()
        await self._alerts().settled(ref)
        await self._forget_after_final()

    async def _open_standalone(self, db: AsyncSession, mig: StackMigration, key: str) -> bool:
        text = (mig.result or {}).get(key)
        op = await db.get(Operation, UUID(str(text))) if text else None
        return op is not None and op.status not in FINAL

    async def _standalone_open(self, db: AsyncSession, mig: StackMigration) -> bool:
        """A start or stop asked for by an administrator has no outcome yet."""
        for key in ("start_origin", "start_new", "arrival_stop_retry"):
            if await self._open_standalone(db, mig, key):
                return True
        return False

    @staticmethod
    def _origin_down(mig: StackMigration) -> bool:
        """The last start on the old node did not end well (the stack ran there before)."""
        return (mig.result or {}).get("origin_healthy") is False and (
            mig.origin_was_running is not False
        )

    async def start_new(
        self,
        mid: UUID,
        user: str,
        *,
        confirm: Confirm,
    ) -> UUID:
        return await back.start_new(self, mid, user, confirm=confirm)

    async def start_origin(
        self,
        mid: UUID,
        user: str,
        *,
        confirm: Confirm,
        arrival_lost: bool = False,
    ) -> UUID:
        """ "Start on the old node" from ``rollback_failed`` (stage 10 point 57 rules):
        Portainer must say it no longer deploys the stack on the new node (after a create),
        and the new node must answer and show no container of the key running or with a
        restart policy other than "no" (``always`` starts again when Docker's daemon
        restarts even after a manual stop; ``unless-stopped`` and ``on-failure`` restart a
        container that crashes). The migration stays ``rollback_failed`` until the start is
        healthy.

        Also from ``rolled_back`` and ``returned`` when the start there did not end well: the
        new node was stopped before those states, so it is asked only if it is connected.
        ``arrival_lost`` (the new node is gone, ``rollback_failed`` only): it is not asked;
        its key becomes a remnant, stopped as soon as the node returns."""
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            await self._start_origin_gate(db, mig, arrival_lost)
            state, target = mig.state, mig.target_node_id
            keys = {k for k in (mig.recreated_key, mig.expected_key) if k}
        if not arrival_lost and (state == S.ROLLBACK_FAILED.value or self._connected(target)):
            await self._arrival_down(mid, target, keys)
        if state == S.ROLLBACK_FAILED.value and mig.recreate_route == move.ROUTE:
            # Best effort: refused or silent, the end of this start asks again (``updates``).
            await move.back_to_origin(self, mid, tries=1, within=move.BACK_WITHIN)
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            if mig.state != state:
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            await self._start_origin_gate(db, mig, arrival_lost)
            if not arrival_lost and await self._arrival_busy_in(db, mid, target):
                raise MigrationRefusedError(
                    "a step on the new node has no outcome", code="outcome_unknown"
                )
            stack = await db.get(Stack, mig.stack_id)
            containers = list(mig.stopped_containers or [])
            if not containers and (mig.result or {}).get("stop_unknown"):
                # The stop's outcome is unknown: without its hold, the agent starts (or finds
                # running) the stack's containers by name.
                containers = sorted(
                    c.key
                    for c in await db.scalars(
                        select(Component).where(Component.stack_id == mig.stack_id)
                    )
                    if c.kind == ComponentKind.CONTAINER.value and c.present
                )
            if arrival_lost:
                await self._lost_arrival_claim(db, mig, now)
            op = await self.create_child(
                db,
                type_=rm.TYPE_STACK_START,
                node_id=mig.origin_node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=user,
                params={
                    "stack_key": mig.expected_key,
                    "mode": "held",
                    "hold_operation_id": str(mig.stop_operation_id or ""),
                    "restore_restart_policy": True,
                    "policies": mig.previous_policies or [],
                    "containers": containers,
                    "health_timeout_s": max(
                        30, (stack.health_timeout_minutes if stack else 5) * 60
                    ),
                    "start_origin": True,
                },
                now=now,
                migration_id=mig.id,
            )
            mig.result = {**(mig.result or {}), "start_origin": str(op.id)}
            mig.updated_at = now
            await confirm(db, mig, operation=str(op.id))
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return op_id

    async def _start_origin_gate(
        self, db: AsyncSession, mig: StackMigration, arrival_lost: bool
    ) -> None:
        if await self._standalone_open(db, mig):
            raise MigrationRefusedError("a step on the nodes runs", code="wrong_state")
        if arrival_lost:
            if mig.state != S.ROLLBACK_FAILED.value:
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            if not self._lost(await db.get(Node, mig.target_node_id), m.ARRIVAL_LOST):
                raise MigrationRefusedError("the new node is not lost", code="arrival_not_lost")
            return
        parent = await self._stretch(db, mig)
        if (parent is not None and parent.status not in FINAL) or not (
            mig.state == S.ROLLBACK_FAILED.value
            or (mig.state in (S.ROLLED_BACK.value, S.RETURNED.value) and self._origin_down(mig))
        ):
            raise MigrationRefusedError("not possible in this state", code="wrong_state")

    async def _arrival_down(self, mid: UUID, target: UUID, keys: set[str]) -> None:
        """Refused unless the new node shows, now, that the stack does not run there and will
        not start by itself."""
        try:
            settled = await self._arrival_settled(mid, now_only=True)
        except _ClosingError:
            settled = "unknown"
        if settled == "unknown":
            raise MigrationRefusedError(
                "Portainer may still deploy the stack on the new node: check it there first",
                code="portainer_deploying",
            )
        if not await self._fresh_inventory(target, m.REQUEST_INVENTORY):
            raise MigrationRefusedError("the new node does not answer", code="arrival_unreachable")
        async with self.runtime.session_factory() as db:
            here = mp.containers_in(await self._inventory(db, target), keys)
        if any(str(c.get("state")) == "running" for c in here):
            raise MigrationRefusedError("the stack runs on the new node", code="arrival_running")
        if any(str(c.get("restart_policy") or "") not in ("no", "") for c in here):
            # As the remnant rule (``inventory/apply.py``): a container that may run again.
            raise MigrationRefusedError(
                "a container of the stack on the new node may start again: stop it again from"
                " Ferryway, or set its restart policy to no on that node",
                code="arrival_restart_policy",
            )
        if await self._arrival_busy(mid, target):
            raise MigrationRefusedError(
                "a step on the new node has no outcome", code="outcome_unknown"
            )

    async def _lost_arrival_claim(
        self, db: AsyncSession, mig: StackMigration, now: datetime
    ) -> None:
        """The key reserved on a lost new node becomes a remnant: whatever was created there is
        stopped when the node returns."""
        await db.execute(
            update(StackKeyClaim)
            .where(
                StackKeyClaim.migration_id == mig.id,
                StackKeyClaim.node_id == mig.target_node_id,
                StackKeyClaim.closed_at.is_(None),
            )
            .values(closed_at=now, closed_reason="rolled_back")
            .execution_options(synchronize_session=False)
        )
        db.add(
            StackKeyClaim(
                node_id=mig.target_node_id,
                key=mig.recreated_key or mig.expected_key or "",
                stack_id=mig.stack_id,
                kind=ClaimKind.REMNANT.value,
                migration_id=mig.id,
                origin_unreachable=True,
                created_at=now,
            )
        )

    async def retry_arrival_stop(
        self, mid: UUID, user: str, confirm: Confirm | None = None
    ) -> UUID:
        """ "Retry the stop on the new node" from ``rollback_failed`` (design, state machine):
        ``stack.stop`` RELOCATE with the restart policy "no" on the new node. Not while the
        central is held after a recovery (the stack there may be the live one)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if not (await self._flags(db, mig, admin=True))["arrival_stop"]:
                if await self.runtime.recovery_hold.held(db):
                    raise MigrationRefusedError(hold.MESSAGE, code="recovery_hold")
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            if not self._connected(mig.target_node_id):
                raise MigrationRefusedError(
                    "the new node is not connected", code="arrival_unreachable"
                )
            op = await self.create_child(
                db,
                type_=rm.TYPE_STACK_STOP,
                node_id=mig.target_node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=user,
                params={
                    "stack_key": mig.recreated_key or mig.expected_key or "",
                    "purpose": "relocate",
                    "set_restart_policy_no": True,
                    "keep_stopped": True,
                    "rollback": True,
                    "arrival_stop_retry": True,
                },
                now=now,
                migration_id=mig.id,
            )
            mig.result = {**(mig.result or {}), "arrival_stop_retry": str(op.id)}
            mig.updated_at = now
            if confirm is not None:
                await confirm(db, mig, operation=str(op.id))
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return op_id

    async def remove_prepared(
        self,
        mid: UUID,
        user: str,
        *,
        confirm: Confirm,
    ) -> UUID:
        """ "Remove what was prepared / left" on the arrival node: after a return, the held
        stack with its key (P31), otherwise only the labelled leftovers (P8, no key). A
        Portainer stack this migration created there is deleted first (P31), as part of the
        accepted operation: otherwise a start or redeploy in Portainer would run it on both
        nodes."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if not (await self._flags(db, mig, admin=True))["remove_prepared"]:
                raise MigrationRefusedError("nothing to remove in this state", code="wrong_state")
            if not self._connected(mig.target_node_id):
                raise MigrationRefusedError(
                    "the arrival node is not connected", code="arrival_unreachable"
                )
            in_portainer = bool(mp.ledger_names(mig.arrival_objects, "portainer_stack"))
            if in_portainer and await arrival.other_instance(
                db, mig.target_node_id, arrival.arrival_instance(mig)
            ):
                # With its containers gone the remnant claim closes: nothing would stop a stack
                # that Portainer, which Ferryway cannot ask, starts there again.
                raise MigrationRefusedError(
                    "the new node is not linked any more to the Portainer that has the stack",
                    code="portainer_other_instance",
                )
            returned = mig.state == S.RETURNED.value
            key = ""
            hold_id = ""
            if returned:
                key = next((n for n in mp.ledger_names(mig.arrival_objects, "container")), "")
                hold_id = await self._arrival_hold(db, mig)
            op = await self.create_child(
                db,
                type_=m.TYPE_STACK_REMOVE,
                node_id=mig.target_node_id,
                stack_id=mig.stack_id,
                restore_id=None,
                parent_id=None,
                requested_by=user,
                params={
                    "stack_key": key,
                    "hold_operation_id": hold_id,
                    "volumes": mp.ledger_names(mig.arrival_objects, "volume"),
                    "networks": [
                        str(e["name"])
                        for e in mig.arrival_objects or []
                        if e.get("kind") == "network" and e.get("created")
                    ],
                    "remove_project_networks": returned,
                    "remove_prepared": True,
                    "portainer_first": in_portainer,
                    "timeout_s": int(m.TIMEOUTS[m.TYPE_STACK_REMOVE].total_seconds()),
                },
                now=now,
                migration_id=mig.id,
            )
            mig.result = {
                **(mig.result or {}),
                "remove_prepared": str(op.id),
                "remove_by": {
                    "name": getattr(confirm, "actor_name", None),
                    "ip": getattr(confirm, "ip", None),
                },
            }
            await confirm(db, mig, operation=str(op.id))
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return op_id

    @staticmethod
    async def _arrival_hold(db: AsyncSession, mig: StackMigration) -> str:
        """The hold of the stack left on the new node: the return's stop, or, when that node was
        lost, the stop sent when it came back with the stack running."""
        kept = (mig.result or {}).get("return_stop")
        if kept:
            return str(kept)
        for op in await db.scalars(
            select(Operation)
            .where(
                Operation.stack_id == mig.stack_id,
                Operation.node_id == mig.target_node_id,
                Operation.type == rm.TYPE_STACK_STOP,
                Operation.status == OperationStatus.SUCCEEDED.value,
                Operation.created_at >= mig.created_at,
            )
            .order_by(Operation.created_at.desc())
        ):
            if (op.params or {}).get("remnant_claim"):
                return mp.hold_of(op.result, op.id)
        return ""

    async def retry(self, mid: UUID, user: str, confirm: Confirm | None = None) -> UUID:
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            if mig.state not in (S.CANCELLED.value, S.FAILED.value, S.RETURNED.value):
                raise MigrationRefusedError("not possible in this state", code="wrong_state")
            stack_id, target = mig.stack_id, mig.target_node_id
            choices: dict[str, Any] = {
                "accepted": [],
                "macvlan_parents": (mig.choices or {}).get("macvlan_parents") or {},
                "images_from": (mig.choices or {}).get("images_from") or routes.OLD_NODE,
            }
        return await self.create(
            stack_id, target, user, retry_of=mid, choices=choices, confirm=confirm
        )

    async def close_unknown_child(
        self,
        mid: UUID,
        op_id: UUID,
        user: str,
        *,
        confirm: Callable[[AsyncSession], Awaitable[None]],
    ) -> None:
        try:
            await self.close_child(op_id, user, confirm, restore_id=mid)
        except LookupError:
            raise MigrationRefusedError("step not found", code="not_found", status=404) from None
        except ValueError:
            raise MigrationRefusedError("the step's outcome is known", code="wrong_state") from None

    # --- frames ---------------------------------------------------------------------------

    async def build_frame(self, db: AsyncSession, op: Operation) -> pb.Operation | None:
        """The frame of a child, from its safe parameters and, in memory only, the stack's
        definition (volume options) and the repository password."""
        keys = self.runtime.keys
        params = op.params or {}
        mig = await db.get(StackMigration, op.migration_id) if op.migration_id else None
        if keys is None or mig is None:
            return None
        frame = pb.Operation(operation_id=str(op.id), type=op.type)
        repo: Repository | None = None
        if op.type in m.READING_TYPES or op.type in m.WRITING_TYPES:
            repo_id = _uuid(params.get("repository_id"))
            repo = await db.get(Repository, repo_id) if repo_id else None
            if repo is None:
                return None

        async def repository() -> pb.RestoreRepository:
            assert repo is not None and keys is not None
            return pb.RestoreRepository(
                url="rest:"
                + await address.repository_url(db, op.node_id, repo.destination_id, repo.id),
                password=keys.repository_password(repo.id),
            )

        kinds = {"volume": pb.RESTORE_ITEM_KIND_VOLUME, "bind": pb.RESTORE_ITEM_KIND_BIND}
        t = op.type
        if t == m.TYPE_SOURCE_CHECK:
            frame.migration_source_check.CopyFrom(
                pb.MigrationSourceCheckParams(
                    stack_key=str(params.get("stack_key")),
                    stack_id=str(op.stack_id),
                    volumes=[str(v) for v in params.get("volumes") or []],
                    binds=[str(b) for b in params.get("binds") or []],
                    timeout_s=int(params.get("timeout_s") or 0),
                )
            )
        elif t == m.TYPE_CHECK:
            bundle = await self._bundle(db, mig.stack_id)
            desc = rplan.description(bundle)
            del bundle
            settings = specs.wanted(keys, mig)
            parents = (mig.choices or {}).get("macvlan_parents") or {}
            p = pb.MigrationCheckParams(
                project_key=mig.expected_key or "",
                container_names=rplan.container_names(desc),
                volumes=[
                    self._volume_params(desc, mig, i["target"])
                    for i in mig.items
                    if i["kind"] == "volume"
                ],
                bind_paths=[str(b) for b in params.get("binds") or []],
                ports=[
                    pb.PublishedPort(
                        host_ip=pt["host_ip"], host_port=pt["port"], protocol=pt["protocol"]
                    )
                    for pt in _ports(desc)
                ],
                image_refs=[str(r) for r in params.get("image_refs") or []],
                space=[
                    pb.MigrationSpaceItem(
                        kind=str(s["kind"]), name=str(s["name"]), bytes=int(s["bytes"])
                    )
                    for s in params.get("space") or []
                ],
                own_migration_ids=[str(i) for i in params.get("own_migration_ids") or []],
                own_paths=[str(i) for i in params.get("own_paths") or []],
                timeout_s=int(params.get("timeout_s") or 0),
            )
            for n in params.get("networks") or []:
                spec = settings.get(str(n["name"]))
                if spec is None:
                    continue
                p.networks.append(
                    pb.MigrationNetworkCheck(
                        spec=spec,
                        parent_override=str(parents.get(n["name"]) or ""),
                        fixed_ipv4=n.get("fixed_ipv4") or [],
                        fixed_ipv6=n.get("fixed_ipv6") or [],
                    )
                )
            frame.migration_check.CopyFrom(p)
        elif t == m.TYPE_COPY:
            assert repo is not None
            stack = await db.get(Stack, op.stack_id) if op.stack_id else None
            if stack is None:
                return None
            frame.migration_copy.CopyFrom(
                pb.MigrationCopyParams(
                    backup=pb.BackupParams(
                        stack_key=str(params.get("stack_key")),
                        stack_id=str(op.stack_id),
                        volumes=[str(v) for v in params.get("volumes") or []],
                        binds=[str(b) for b in params.get("binds") or []],
                        containers=[str(c) for c in params.get("containers") or []],
                        repository_url=await address.repository_url(
                            db, op.node_id, repo.destination_id, repo.id
                        ),
                        repository_password=keys.repository_password(repo.id),
                        parent_snapshot_id=str(params.get("parent_snapshot_id") or ""),
                        downtime_limit_s=int(params.get("downtime_limit_s") or 0),
                        health_timeout_s=int(params.get("health_timeout_s") or 0),
                        # Why is the central's to say: the node reports "option".
                        full_check=params.get("full_check") not in (None, "first_copy"),
                        limit_upload_kib=await address.upload_limit_kib(db, op.node_id),
                    ),
                    mode=pb.MIGRATION_COPY_MODE_FINAL
                    if params.get("mode") == "final"
                    else pb.MIGRATION_COPY_MODE_HOT,
                    hold_operation_id=str(params.get("hold_operation_id") or ""),
                    migration_id=str(mig.id),
                )
            )
        elif t == m.TYPE_IMAGE_EXPORT:
            stack = await db.get(Stack, op.stack_id) if op.stack_id else None
            frame.image_export.CopyFrom(
                pb.ImageExportParams(
                    stack_key=stack.key if stack else "",
                    stack_id=str(op.stack_id),
                    repository=await repository(),
                    references=[str(r) for r in params.get("references") or []],
                    platform=str(params.get("platform") or ""),
                    timeout_s=int(params.get("timeout_s") or 0),
                )
            )
        elif t == m.TYPE_IMAGE_IMPORT:
            frame.image_import.CopyFrom(
                pb.ImageImportParams(
                    repository=await repository(),
                    images=[
                        pb.ImageImportItem(
                            snapshot_id=str(i["snapshot_id"]),
                            source_image_id=str(i["source_image_id"]),
                            references=[str(r) for r in i["references"]],
                            tar_bytes=int(i["tar_bytes"]),
                            sha256=str(i["sha256"]),
                            replace_tag=bool(i["replace_tag"]),
                        )
                        for i in params.get("images") or []
                    ],
                    platform=str(params.get("platform") or ""),
                    timeout_s=int(params.get("timeout_s") or 0),
                )
            )
        elif t == m.TYPE_ADDRESS_PROBE:
            frame.network_address_probe.CopyFrom(
                pb.NetworkAddressProbeParams(
                    network=str(params.get("network")),
                    ipv4=[str(a) for a in params.get("ipv4") or []],
                    timeout_s=int(params.get("timeout_s") or 0),
                )
            )
        elif t == m.TYPE_STACK_REMOVE:
            if params.get("portainer_first"):
                return None  # its Portainer stack is still there (arrival.remove_portainer_first)
            frame.stack_remove.CopyFrom(
                pb.StackRemoveParams(
                    stack_key=str(params.get("stack_key") or ""),
                    stack_id=str(op.stack_id),
                    hold_operation_id=str(params.get("hold_operation_id") or ""),
                    volumes=[str(v) for v in params.get("volumes") or []],
                    networks=[str(n) for n in params.get("networks") or []],
                    remove_project_networks=bool(params.get("remove_project_networks")),
                    migration_id=str(mig.id),
                    timeout_s=int(params.get("timeout_s") or 0),
                )
            )
        elif t == rm.TYPE_VOLUME_CREATE:
            bundle = await self._bundle(db, mig.stack_id)
            desc = rplan.description(bundle)
            del bundle
            frame.restore_volume_create.CopyFrom(
                self._volume_params(desc, mig, str(params.get("volume")))
            )
        elif t == rm.TYPE_NETWORK_CREATE:
            spec = specs.wanted(keys, mig).get(str(params.get("network")))
            if spec is None:
                return None
            parents = (mig.choices or {}).get("macvlan_parents") or {}
            facts = (mig.preflight or {}).get("facts") or {}
            spec = specs.with_parent(spec, parents.get(spec.name), facts.get("arrival"))
            if spec is None:
                return None
            if spec.name in specs.moved_subnets(facts):
                del spec.ipam[:]
            frame.restore_network_create.CopyFrom(spec)
        elif t == rm.TYPE_DATA:
            frame.restore_data.CopyFrom(
                pb.RestoreDataParams(
                    repository=await repository(),
                    snapshot_id=str(params.get("snapshot_id")),
                    # Only the return writes on a held stack of the node (the old one).
                    stack_key=str(params.get("stack_key") or ""),
                    items=[
                        pb.RestoreDataItem(
                            kind=kinds[i["kind"]],
                            source=i["source"],
                            target=i["target"] if i["kind"] == "volume" else "",
                            overwrite_nonempty=bool(i.get("overwrite_nonempty")),
                        )
                        for i in params.get("items") or []
                    ],
                )
            )
        elif t == rm.TYPE_IMAGES_CHECK:
            frame.restore_images_check.CopyFrom(
                pb.RestoreImagesCheckParams(
                    repository=await repository(),
                    meta_snapshot_id=str(params.get("meta_snapshot_id") or ""),
                    pull=bool(params.get("pull")),
                )
            )
        elif t in (rm.TYPE_STACK_RECREATE, rm.TYPE_STACK_CHECK):
            p2 = pb.RestoreStackRecreateParams(
                repository=await repository(),
                meta_snapshot_id=str(params.get("meta_snapshot_id") or ""),
                source=pb.RESTORE_DEFINITION_SOURCE_COMPOSE_FILES
                if params.get("source") == "agent_compose"
                else pb.RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION,
                pull=bool(params.get("pull")),
                health_timeout_s=int(params.get("health_timeout_s") or 0),
            )
            if t == rm.TYPE_STACK_RECREATE:
                frame.restore_stack_recreate.CopyFrom(p2)
            else:
                frame.restore_stack_check.CopyFrom(p2)
        elif t == rm.TYPE_STACK_STOP:
            frame.stack_stop.CopyFrom(
                pb.StackStopParams(
                    stack_key=str(params.get("stack_key")),
                    stack_id=str(op.stack_id),
                    purpose=pb.STACK_HOLD_PURPOSE_RELOCATE,
                    set_restart_policy_no=bool(params.get("set_restart_policy_no")),
                    keep_stopped=bool(params.get("keep_stopped")),
                )
            )
        elif t == rm.TYPE_STACK_START:
            mode = {
                "held": pb.STACK_START_MODE_HELD,
                "check": pb.STACK_START_MODE_CHECK,
                "listed": pb.STACK_START_MODE_LISTED,
            }[str(params.get("mode"))]
            frame.stack_start.CopyFrom(
                pb.StackStartParams(
                    stack_key=str(params.get("stack_key")),
                    mode=mode,
                    hold_operation_id=str(params.get("hold_operation_id") or ""),
                    restore_restart_policy=bool(params.get("restore_restart_policy")),
                    policies=[
                        pb.RestoreContainerPolicy(
                            container=str(p.get("container")),
                            name=str(p.get("name")),
                            max_retries=int(p.get("max_retries") or 0),
                        )
                        for p in params.get("policies") or []
                        if p.get("container") and p.get("name")
                    ],
                    containers=[str(c) for c in params.get("containers") or []],
                    health_timeout_s=int(params.get("health_timeout_s") or 0),
                )
            )
        else:
            return None
        return frame

    @staticmethod
    def _volume_params(
        desc: dict[str, Any], mig: StackMigration, name: str
    ) -> pb.RestoreVolumeCreateParams:
        spec = rplan.volume_spec(desc, name) or {"driver": "", "driver_opts": {}, "labels": {}}
        return pb.RestoreVolumeCreateParams(
            name=name,
            driver=spec["driver"],
            driver_opts=spec["driver_opts"],
            labels={**spec["labels"], m.MIGRATION_LABEL: str(mig.id)},
        )

    def summarize_result(self, msg: pb.OperationResult) -> dict[str, Any]:
        """As the restore's. Of the networks of ``migration.source.check`` only names are kept:
        their labels and options may hold a credential, and the result of an operation is
        shown to every role. The exact settings wait in memory for :meth:`_check_done`."""
        out = super().summarize_result(msg)
        if msg.WhichOneof("typed_result") == "migration_source_check":
            op_id = _uuid(msg.operation_id)
            if op_id is not None:
                self._network_specs[op_id] = specs.of_result(msg)
                while len(self._network_specs) > SPECS_WAITING:
                    del self._network_specs[next(iter(self._network_specs))]
            found = msg.migration_source_check
            fixed = {a.network for a in found.fixed_addresses}
            out["networks"] = [
                {
                    "spec": {"name": n.spec.name, "driver": n.spec.driver},
                    "external": n.external,
                    "docker_subnet": specs.docker_subnet(n.spec, fixed),
                    "containers": [clean_text(c, 255) for c in n.containers],
                }
                for n in found.networks
            ]
        return out

    def child_final(self, op_id: UUID, parent_id: UUID | None, restore_id: UUID | None) -> None:
        mid = restore_id
        if mid is None:
            return
        if parent_id is None:
            self.spawn(self._store_outcome(mid, op_id))
        else:
            self.spawn(self.advance(mid))

    async def dispatch(self, op_id: UUID) -> None:
        try:
            async with self._locks.setdefault(op_id, asyncio.Lock()):
                go_on = await arrival.remove_portainer_first(self, op_id)
        finally:
            self._locks.pop(op_id, None)
        if go_on:
            await super().dispatch(op_id)

    async def _store_outcome(self, mid: UUID, op_id: UUID) -> None:
        """:meth:`_standalone_done`, again while the database refuses: nothing else looks at
        these operations once they are final. Not for the checks: the sweep runs those again
        (:meth:`_restart_checks`), because their first result is partly in memory only."""
        while not self._closing:
            try:
                return await self._standalone_done(mid, op_id)
            except DBAPIError:
                async with read_session(self.runtime.session_factory) as db:
                    kind = await db.scalar(select(Operation.type).where(Operation.id == op_id))
                if kind in _CHECK_FACTS:
                    raise
                log.warning("operation %s: outcome not stored, trying again", op_id)
                await asyncio.sleep(OUTCOME_RETRY.total_seconds())

    async def _restart_checks(self, now: datetime) -> None:
        """Checks that stopped halfway because the central could not store a step (a busy
        database): no operation of theirs is pending on a node and nothing moved for a while.
        They run again from the start; the new generation makes a late result of the old ones
        void. Without this the migration would stay in its checks until a restart."""
        async with read_session(self.runtime.session_factory) as db:
            checking = {
                mig.id: mig.updated_at
                for mig in await db.scalars(
                    select(StackMigration).where(
                        StackMigration.state.in_((S.CHECKING.value, S.SWITCH_CHECKING.value))
                    )
                )
            }
            stopped = []
            for mid, updated_at in checking.items():
                checks = (
                    Operation.migration_id == mid,
                    Operation.parent_id.is_(None),
                    Operation.type.in_(tuple(_CHECK_FACTS)),
                )
                if await db.scalar(
                    select(Operation.id).where(*checks, Operation.status.in_(ACTIVE)).limit(1)
                ):
                    continue
                ended = await db.scalar(select(func.max(Operation.finished_at)).where(*checks))
                last = max(updated_at, ended) if ended is not None else updated_at
                quiet = CHECKS_QUIET * 2 ** min(self._checks_restarted.get(mid, 0), 8)
                if last <= now - min(quiet, CHECKS_QUIET_MAX):
                    stopped.append(mid)
        self._checks_restarted = {k: v for k, v in self._checks_restarted.items() if k in checking}
        for mid in stopped:
            self._checks_restarted[mid] = self._checks_restarted.get(mid, 0) + 1
            log.warning("migration %s: the checks stopped halfway, running them again", mid)
            await self._start_checks(mid)

    async def _standalone_done(self, mid: UUID, op_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            mig = await db.get(StackMigration, mid)
        if op is None or mig is None:
            return
        if op.type in _CHECK_FACTS:
            await self._check_done(mid, op)
        elif op.type == rm.TYPE_STACK_START and (op.params or {}).get("start_origin"):
            res = op.result or {}
            healthy = op.status == OperationStatus.SUCCEEDED.value and bool(res.get("healthy"))
            async with self.runtime.session_factory() as db:
                row = await db.get(StackMigration, mid, with_for_update=True)
                assert row is not None
                if healthy and row.state in (S.ROLLED_BACK.value, S.RETURNED.value):
                    row.stop_operation_id = None
                    row.updated_at = utcnow()
                    if row.state == S.RETURNED.value:
                        row.failure_step = row.failure_reason = None
                    row.result = {**(row.result or {}), "origin_healthy": True}
                elif healthy and row.state == S.ROLLBACK_FAILED.value:
                    # As the end of an automatic rollback (``_rollback_finish``).
                    row.stop_operation_id = None
                    row.state = S.ROLLED_BACK.value
                    row.recreated_key = None
                    row.portainer_create_sent_at = None
                    row.updated_at = utcnow()
                    row.result = {
                        **(row.result or {}),
                        "rollback": None,
                        "arrival_touched": False,
                        "stopped": False,
                        "stop_unknown": None,
                        "was_rolled_back": True,
                        "origin_healthy": True,
                        "after_checks": S.ROLLED_BACK.value,
                    }
                ref = await self._ref(db, row, row.origin_node_id)
                await db.commit()
            if healthy:
                await self._alerts().stack_restarted(ref)
            else:
                await self._alerts().stack_not_restarted(ref, [], "start_origin_not_healthy")
        elif op.type == rm.TYPE_STACK_START and (op.params or {}).get("start_new"):
            await back.started_new(self, mid, op)
        elif op.type == rm.TYPE_STACK_STOP and (op.params or {}).get("arrival_stop_retry"):
            code = failure_code(op.result or {})
            if op.status == OperationStatus.SUCCEEDED.value or code == "stack_unknown":
                async with self.runtime.session_factory() as db:
                    row = await db.get(StackMigration, mid, with_for_update=True)
                    assert row is not None
                    if op.status == OperationStatus.SUCCEEDED.value:
                        row.arrival_stop_id = op.id
                    row.result = {**(row.result or {}), "arrival_stopped": str(op.id)}
                    await db.commit()
        elif op.type == m.TYPE_STACK_REMOVE and (op.params or {}).get("remove_prepared"):
            if op.status != OperationStatus.SUCCEEDED.value:
                return
            res = op.result or {}
            gone = [
                (str(o.get("kind")), str(o.get("name")))
                for o in res.get("objects") or []
                if o.get("state") in ("removed", "already_gone")
            ]
            async with self.runtime.session_factory() as db:
                row = await db.get(StackMigration, mid, with_for_update=True)
                assert row is not None
                ledger = mp.ledger_remove(row.arrival_objects, gone)
                if (op.params or {}).get("stack_key"):
                    ledger = [e for e in ledger if e.get("kind") not in ("container",)]
                    for claim in await db.scalars(
                        select(StackKeyClaim).where(
                            StackKeyClaim.migration_id == mid,
                            StackKeyClaim.node_id == row.target_node_id,
                            StackKeyClaim.closed_at.is_(None),
                        )
                    ):
                        claim.closed_at, claim.closed_reason = utcnow(), "removed"
                row.arrival_objects = ledger
                await db.commit()

    async def child_accepted(self, op_id: UUID) -> None:
        return None

    # --- restart, hold, sweep ---------------------------------------------------------------

    async def recover(self) -> None:
        """At startup: children left sent or running become unknown; checks end (run them
        again); a switch is marked so that it rolls back (or fails) instead of moving forward;
        unsent children of a switch's forward steps are not sent."""
        await self.recover_children()
        now = utcnow()
        async with self.runtime.session_factory() as db:
            for mig in await db.scalars(
                select(StackMigration).where(
                    StackMigration.state.in_((S.CHECKING.value, S.SWITCH_CHECKING.value))
                )
            ):
                for op in await db.scalars(
                    select(Operation).where(
                        Operation.migration_id == mig.id,
                        Operation.parent_id.is_(None),
                        Operation.type.in_(tuple(_CHECK_FACTS)),
                        Operation.status.in_(ACTIVE),
                    )
                ):
                    op.result = {"outcome": "failed", "failure": "central_restarted"}
                    await self.finalize_child(
                        db, op, OperationStatus.FAILED, "central_restarted", now
                    )
                mig.state = str((mig.result or {}).get("after_checks") or S.READY.value)
                mig.preflight = {**(mig.preflight or {}), "pending": False, "checks": []}
                mig.preflight_at = None
                mig.failure_reason = "central_restarted"
            for mig in await db.scalars(
                select(StackMigration).where(
                    StackMigration.state.in_((S.SWITCHING.value, S.ROLLING_BACK.value))
                )
            ):
                mig.result = {
                    **(mig.result or {}),
                    "central_restarted": True,
                    "restart_handled": False,
                }
                if mig.phase in ("waiting_portainer", "waiting_meta"):
                    mig.phase = None  # a wait of a forward step: the rollback decides now
                if mig.step in _FORWARD and not (mig.result or {}).get("rollback"):
                    for op in await db.scalars(
                        select(Operation).where(
                            Operation.migration_id == mig.id,
                            Operation.parent_id.is_not(None),
                            Operation.status == OperationStatus.PENDING.value,
                            Operation.type.in_(m.CHILD_TYPES),
                        )
                    ):
                        op.result = {"outcome": "failed", "failure": "central_restarted"}
                        await self.finalize_child(
                            db, op, OperationStatus.FAILED, "central_restarted", now
                        )
            await db.commit()

    async def close_inherited(self) -> int:
        """While the central is held after a recovery: open stretches of the restored catalog
        end ``failed`` ``recovery_hold`` with no step on the nodes."""
        async with self.runtime.session_factory() as db:
            limit = await self.runtime.recovery_hold.cutoff(db)
            if limit is None:
                return 0
            ids = list(
                await db.scalars(
                    select(StackMigration.id)
                    .join(Operation, Operation.migration_id == StackMigration.id)
                    .where(
                        Operation.type.in_(m.PARENT_TYPES),
                        Operation.status.in_(
                            (OperationStatus.PENDING.value, OperationStatus.RUNNING.value)
                        ),
                        Operation.created_at < limit,
                    )
                )
            )
        closed = 0
        for mid in set(ids):
            if await self._close_inherited(mid):
                closed += 1
        return closed

    async def _close_inherited(self, mid: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            if mig is None:
                return False
            parent = await self._stretch(db, mig)
            if parent is None or parent.status in FINAL:
                return False
            if not await hold.inherited(self.runtime.recovery_hold, db, parent.created_at):
                return False
            for child in await db.scalars(
                select(Operation).where(
                    Operation.parent_id == parent.id,
                    Operation.status == OperationStatus.PENDING.value,
                )
            ):
                child.result = {"outcome": "failed", "failure": "central_restarted"}
                await self.finalize_child(
                    db, child, OperationStatus.FAILED, "central_restarted", now
                )
            down: tuple[MigrationRef, list[str]] | None = None
            if parent.type == m.TYPE_SWITCH and mig.switched_at is None:
                sent = await guard.earlier_stop(db, parent.id, mig.origin_node_id)
                if mig.stop_operation_id is None and sent is not None:
                    # Its answer never reached this catalog: it may have stopped the stack.
                    mig.stop_operation_id = sent.id
                    mig.origin_was_running = True
                    mig.result = {**(mig.result or {}), "stop_unknown": str(sent.id)}
                if mig.stop_operation_id is not None:
                    down = (
                        await self._ref(db, mig, mig.origin_node_id),
                        list(mig.stopped_containers or []),
                    )
            if down is not None:
                state = S.ROLLBACK_FAILED.value
            elif parent.type == m.TYPE_PRECOPY:
                state = str((mig.result or {}).get("after_checks") or S.READY.value)
            elif parent.type == m.TYPE_SWITCH:
                state = S.PENDING_CONFIRMATION.value if mig.switched_at else S.PRECOPIED.value
            else:
                state = self._back_state(mig, parent.type)
            if parent.type == m.TYPE_RETURN:
                state, down = await back.closed_by_hold(self, db, mig, parent)
            await self._end(db, mig, parent, OperationStatus.FAILED, hold.REASON, state)
            await db.commit()
        if down is not None:
            await self._alerts().stack_not_restarted(*down, hold.REASON)
        log.warning(
            "migration %s was open in the restored catalog: its step closed (recovery hold)", mid
        )
        return True

    async def _idle(self) -> bool:
        """No migration outside a final state and no child of one active or unknown: the
        sweep has nothing to do. One read-only transaction (on SQLite a deferred ``BEGIN``
        that does not queue at the engine's write gate): the sweep runs every 2 s next to
        the restore service's, and every gated transaction delays the others."""
        async with read_session(self.runtime.session_factory) as db:
            if await db.scalar(
                select(StackMigration.id).where(StackMigration.state.notin_(FINAL_STATES)).limit(1)
            ):
                return False
            return not await db.scalar(
                select(Operation.id)
                .where(
                    Operation.migration_id.is_not(None),
                    Operation.status.in_(ACTIVE),
                )
                .limit(1)
            )

    async def sweep(self, now: datetime | None = None) -> None:
        async with self._sweep_lock:  # one at a time: each reminder is sent once
            await self._sweep(now or utcnow())

    async def _sweep(self, now: datetime) -> None:
        if self._last_purge is None or now - self._last_purge >= bm.PURGE_EVERY:
            self._last_purge = now
            await self.purge(now)
        for mid in await updates.due(self.runtime, StackMigration, self._stretch_open, now):
            self.spawn(self._put_back(mid))
        if await self._idle():
            await self._forget_after_final()
            return
        alerts = await self.sweep_children(now)
        del alerts  # operation_unknown is raised by the stage 7 worker for every type
        await self._restart_checks(now)
        async with self.runtime.session_factory() as db:
            open_ids = list(
                await db.scalars(
                    select(Operation.migration_id).where(
                        Operation.type.in_(m.PARENT_TYPES),
                        Operation.status.in_(
                            (OperationStatus.PENDING.value, OperationStatus.RUNNING.value)
                        ),
                    )
                )
            )
            # Rows another transaction is changing are left to the next sweep: overwriting them
            # would cancel a migration that is being started.
            expired = list(
                await db.scalars(
                    select(StackMigration)
                    .where(
                        or_(
                            (StackMigration.state == S.READY.value)
                            & (StackMigration.expires_at <= now),
                            StackMigration.state.in_(
                                (S.READY.value, S.PRECOPIED.value, S.ROLLED_BACK.value)
                            )
                            & (StackMigration.updated_at <= now - m.IDLE_EXPIRE),
                        )
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            for mig in expired:
                parent = await self._stretch(db, mig)
                if parent is not None and parent.status not in FINAL:
                    continue
                mig.state = S.CANCELLED.value
                mig.failure_reason = "expired"
                await self._settle_final(db, mig, now)
                await self._audit(db, "migration.expired", mig)
            waiting = list(
                await db.scalars(
                    select(StackMigration)
                    .where(
                        StackMigration.state == S.PENDING_CONFIRMATION.value,
                        StackMigration.switched_at <= now - m.REMINDER_AFTER,
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            reminders = []
            for mig in waiting:
                if (mig.result or {}).get("reminded"):
                    continue
                mig.result = {**(mig.result or {}), "reminded": now.isoformat()}
                reminders.append(await self._ref(db, mig, mig.target_node_id))
            if expired or reminders:
                await db.commit()
            else:
                await db.rollback()
        for ref in reminders:
            await self._alerts().waiting(ref)
        await self._warn_waiting_starts(now)
        await self._forget_after_final()
        for mid in {i for i in open_ids if i is not None}:
            self.spawn(self.advance(mid))

    async def _warn_waiting_starts(self, now: datetime) -> None:
        """The stack is stopped everywhere and its start waits for a node that is away: an
        alert after the usual delivery time (:meth:`_patient`), once."""
        async with read_session(self.runtime.session_factory) as db:
            late = [
                op.id
                for op in await db.scalars(
                    select(Operation).where(
                        Operation.migration_id.is_not(None),
                        Operation.type == rm.TYPE_STACK_START,
                        Operation.status == OperationStatus.PENDING.value,
                        Operation.created_at <= now - m.DELIVERY,
                    )
                )
                if (op.params or {}).get("waiting_alert")
            ]
        for op_id in late:
            async with self.runtime.session_factory() as db:
                op = await db.get(Operation, op_id, with_for_update=True)
                if op is None or op.status != OperationStatus.PENDING.value:
                    continue
                params = dict(op.params or {})
                reason = params.pop("waiting_alert", None)
                mig = await db.get(StackMigration, op.migration_id)
                if reason is None or mig is None:
                    continue
                op.params = params
                ref = await self._ref(db, mig, op.node_id)
                await db.commit()
            await self._alerts().stack_not_restarted(ref, [], str(reason))

    async def purge(self, now: datetime | None = None) -> int:
        """The operations (stretches, children, checks, backups of a stretch) of the migrations
        final for more than 180 days, with their steps and logs. Returns how many went.

        An open migration keeps all of its own, however old: a clean-up can wait months for the
        old node. So does one with an operation still open or ``unknown``, until it is closed.
        The migration row stays: it is the stack's history (states, times, who confirmed) and
        tells retention which copies count (``maintenance.plan.migration_context``)."""
        now = now or utcnow()
        cutoff = now - bm.RETENTION
        ended = func.coalesce(StackMigration.closed_at, StackMigration.updated_at)
        kept = select(StackMigration.id).where(
            or_(StackMigration.state.notin_(FINAL_STATES), ended >= cutoff)
        )
        recent = aliased(Operation)
        gone = (
            Operation.migration_id.is_not(None),
            Operation.migration_id.notin_(kept),
            ~select(recent.id)
            .where(
                recent.migration_id == Operation.migration_id,
                or_(
                    recent.status.notin_(FINAL),
                    func.coalesce(recent.finished_at, recent.created_at) >= cutoff,
                ),
            )
            .exists(),
        )
        async with read_session(self.runtime.session_factory) as db:
            if await db.scalar(select(Operation.id).where(*gone).limit(1)) is None:
                return 0
        async with self.runtime.session_factory() as db:
            rows = (
                await db.execute(select(Operation.id, Operation.migration_id).where(*gone))
            ).all()
            ids = [r[0] for r in rows]
            await db.execute(delete(OperationLog).where(OperationLog.operation_id.in_(ids)))
            await db.execute(delete(OperationStep).where(OperationStep.operation_id.in_(ids)))
            await db.execute(
                update(BackupCopy).where(BackupCopy.operation_id.in_(ids)).values(operation_id=None)
            )
            await db.execute(delete(Operation).where(Operation.id.in_(ids)))
            await audit.record(
                db,
                action="maintenance.purge_migrations",
                detail={"migrations": len({r[1] for r in rows}), "operations": len(ids)},
            )
            await db.commit()
        self._child_ids.difference_update(ids)
        for op_id in ids:
            self._log_last.pop(op_id, None)
        return len(ids)

    # --- reading ----------------------------------------------------------------------------

    async def _flags(
        self, db: AsyncSession, mig: StackMigration, *, admin: bool
    ) -> dict[str, bool]:
        parent = await self._stretch(db, mig)
        stretch_open = parent is not None and parent.status not in FINAL
        origin_lost = self._lost(await db.get(Node, mig.origin_node_id), m.ORIGIN_LOST)
        arrival_lost = self._lost(await db.get(Node, mig.target_node_id), m.ARRIVAL_LOST)
        unknown = bool(
            await db.scalar(
                select(Operation.id).where(
                    Operation.migration_id == mig.id,
                    Operation.status == OperationStatus.UNKNOWN.value,
                )
            )
        )
        removing = (mig.result or {}).get("remove_prepared")
        removing_open = False
        if removing:
            op = await db.get(Operation, UUID(str(removing)))
            removing_open = op is not None and op.status not in FINAL
        return mp.can_flags(
            mig.state,
            admin=admin,
            held=await self.runtime.recovery_hold.held(db),
            step=mig.step if stretch_open else None,
            phase=mig.phase,
            stretch_open=stretch_open or removing_open,
            create_sent=mig.portainer_create_sent_at is not None
            or bool((mig.result or {}).get("arrival_touched")),
            has_prepared=bool(mig.arrival_objects),
            origin_lost=origin_lost,
            arrival_lost=arrival_lost,
            origin_down=self._origin_down(mig),
            arrival_down=(mig.result or {}).get("arrival_healthy") is False,
            cleanup_failed=bool((mig.result or {}).get("cleanup_failed")),
            unknown_child=unknown,
            standalone_open=await self._standalone_open(db, mig),
            items_changed=bool(self._items_added(mig)),
        )

    async def summary(self, db: AsyncSession, mig: StackMigration) -> dict[str, Any]:
        stack = await db.get(Stack, mig.stack_id)
        origin = await db.get(Node, mig.origin_node_id)
        target = await db.get(Node, mig.target_node_id)
        return {
            "id": str(mig.id),
            "stack_id": str(mig.stack_id),
            "stack_name": stack.name if stack else None,
            "from_node_id": str(mig.origin_node_id),
            "from_node_name": origin.name if origin else None,
            "to_node_id": str(mig.target_node_id),
            "to_node_name": target.name if target else None,
            "state": mig.state,
            "created_at": mig.created_at.isoformat(),
            "updated_at": mig.updated_at.isoformat(),
            "switched_at": mig.switched_at.isoformat() if mig.switched_at else None,
            "waiting_days": mp.waiting_days(mig.state, mig.switched_at, utcnow()),
            "failure_reason": mig.failure_reason,
        }

    async def detail(self, mid: UUID, *, admin: bool) -> dict[str, Any]:
        async with read_session(self.runtime.session_factory) as db:
            stack_id = await db.scalar(
                select(StackMigration.stack_id).where(StackMigration.id == mid)
            )
        if stack_id is not None and stack_id not in self._repo_ids:  # after a restart
            await self._repo_id(stack_id)
        async with read_session(self.runtime.session_factory) as db:
            mig = await db.get(StackMigration, mid)
            if mig is None:
                raise MigrationRefusedError("migration not found", code="not_found", status=404)
            out = await self.summary(db, mig)
            pre = mig.preflight or {}
            parent = await self._stretch(db, mig)
            steps: list[dict[str, Any]] = []
            children: list[dict[str, Any]] = []
            if parent is not None:
                for s in await db.scalars(
                    select(OperationStep)
                    .where(OperationStep.operation_id == parent.id)
                    .order_by(OperationStep.position)
                ):
                    steps.append(
                        {
                            "name": s.name,
                            "state": s.state,
                            "started_at": s.started_at.isoformat() if s.started_at else None,
                            "finished_at": s.finished_at.isoformat() if s.finished_at else None,
                            "message": s.message,
                        }
                    )
            for op in await db.scalars(
                select(Operation)
                .where(Operation.migration_id == mid, Operation.type.notin_(m.PARENT_TYPES))
                .order_by(Operation.created_at)
            ):
                prog = self.progress.get(op.id)
                children.append(
                    {
                        "id": str(op.id),
                        "type": op.type,
                        "state": op.status,
                        "node_id": str(op.node_id) if op.node_id else None,
                        "step": (
                            mig.step if parent is not None and op.parent_id == parent.id else None
                        ),
                        "progress": {
                            "percent": prog.get("percent"),
                            "bytes_done": None,
                            "total_bytes": None,
                        }
                        if prog
                        else None,
                        "failure_reason": op.failure_reason,
                    }
                )
            stack = await db.get(Stack, mig.stack_id)
            origin = await db.get(Node, mig.origin_node_id)
            bag = mig.result or {}
            down = mig.downtime_ms
            if (
                down is None
                and mig.first_stop_at is not None
                and mig.switched_at is None
                and mig.state
                in (
                    S.SWITCHING.value,
                    S.ROLLING_BACK.value,
                )
            ):
                down = int((utcnow() - mig.first_stop_at).total_seconds() * 1000)
            old_side = None
            if mig.state in (S.PENDING_CONFIRMATION.value, S.CLEANING.value, S.CLOSED.value):
                old_side = {
                    "node_id": str(mig.origin_node_id),
                    "node_name": origin.name if origin else None,
                    "containers": list(mig.stopped_containers or []),
                    "volumes": [
                        {"name": i["source"], "size": i.get("size")}
                        for i in mig.items
                        if i["kind"] == "volume"
                    ],
                    "binds": [i["source"] for i in mig.items if i["kind"] == "bind"],
                    "kept": (mig.removed or {}).get("kept") or [],
                }
            out.update(
                {
                    "checks": pre.get("checks") or [],
                    "checks_pending": bool(pre.get("pending")),
                    "checked_at": mig.preflight_at.isoformat() if mig.preflight_at else None,
                    "choices": {
                        "accepted": (mig.choices or {}).get("accepted") or [],
                        "macvlan_parents": (mig.choices or {}).get("macvlan_parents") or {},
                        "images_from": (mig.choices or {}).get("images_from") or routes.OLD_NODE,
                    },
                    "precopy": {
                        k: v
                        for k, v in (bag.get("precopy") or {}).items()
                        if k not in ("definition_version_id", "items")
                    }
                    or None,
                    "final_full_check": await self._final_full_check(db, mig),
                    "operation_id": str(parent.id) if parent is not None else None,
                    "steps": steps,
                    "children": children,
                    "stopped_at": mig.first_stop_at.isoformat() if mig.first_stop_at else None,
                    "downtime_ms": down,
                    "max_downtime_minutes": stack.max_downtime_minutes if stack else None,
                    "failure_step": mig.failure_step,
                    "route": mig.recreate_route,
                    "route_reason": mig.route_reason,
                    "updates": updates.view(mig),
                    "addresses": bag.get("addresses"),
                    "left": old_side,
                    "prepared": mp.prepared(mig.arrival_objects),
                    "blocked_by": self._blocked_by(mig),
                    "origin_healthy": bag.get("origin_healthy"),
                    "arrival_healthy": bag.get("arrival_healthy"),
                    "origin_data": bag.get("origin_data"),
                    "return_copy": await self._copy_brief(db, bag.get("return_copy_id")),
                    "can": await self._flags(db, mig, admin=admin),
                    "confirmed_by": mig.confirmed_by,
                    "confirmed_at": mig.confirmed_at.isoformat() if mig.confirmed_at else None,
                    "retry_of": str(mig.retry_of) if mig.retry_of else None,
                    "expires_at": mig.expires_at.isoformat() if mig.expires_at else None,
                }
            )
        return out

    @staticmethod
    async def _copy_brief(db: AsyncSession, copy_id: Any) -> dict[str, Any] | None:
        copy = await db.get(BackupCopy, UUID(str(copy_id))) if copy_id else None
        if copy is None:
            return None
        at = copy.snapshot_time or copy.created_at
        return {"copy_id": str(copy.id), "copy_time": at.isoformat()}

    async def open_of(self, db: AsyncSession, stack_id: UUID) -> StackMigration | None:
        row: StackMigration | None = await db.scalar(
            select(StackMigration).where(
                StackMigration.stack_id == stack_id, StackMigration.state.notin_(FINAL_STATES)
            )
        )
        return row

    async def stretch_running(self, db: AsyncSession, stack_id: UUID) -> bool:
        return bool(
            await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == stack_id,
                    Operation.type.in_(m.PARENT_TYPES),
                    Operation.status.in_(ACTIVE),
                )
            )
        )


__all__ = ["MigrationRefusedError", "MigrationService", "OpenMigrationCopies", "plain"]


class OpenMigrationCopies:
    """``Runtime.copies_in_use`` (stage 9): the restores' copies (``inner``) plus the source,
    hot and final copies of every open migration, so retention never forgets a copy
    a stretch reads (design point 29)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
        found: set[UUID] = set(await self.inner.open_copies(db, repository_id))
        rows = await db.execute(
            select(
                StackMigration.source_copy_id,
                StackMigration.hot_copy_id,
                StackMigration.final_copy_id,
            ).where(StackMigration.state.notin_(FINAL_STATES))
        )
        ids = {c for row in rows.all() for c in row if c is not None}
        # What a return copied from the new node: while the migration is open (the old node may
        # hold half of it), then while the stack stays there (until "Remove what was left").
        for mig in await db.scalars(
            select(StackMigration).where(
                or_(
                    StackMigration.state == MigrationState.RETURNED.value,
                    StackMigration.state.notin_(FINAL_STATES),
                )
            )
        ):
            kept = _uuid((mig.result or {}).get("return_copy_id"))
            if kept is not None and (
                mig.state not in FINAL_STATES or mp.ledger_names(mig.arrival_objects, "container")
            ):
                ids.add(kept)
        if ids:
            found |= set(
                await db.scalars(
                    select(BackupCopy.id).where(
                        BackupCopy.id.in_(ids), BackupCopy.repository_id == repository_id
                    )
                )
            )
        return found
