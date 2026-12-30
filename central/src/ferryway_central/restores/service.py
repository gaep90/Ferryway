"""Restore plans, preflight checks and the ``restore`` parent operation
(docs/dev/stage10-central-design.md).

The parent is a persisted step machine: :meth:`RestoreService.advance` reads the restore row,
the parent and its current child from the database and takes one step at a time. It runs
after every child's final state and on every sweep (2 s), and it is re-entrant: a central
restart, an ``unknown`` child resolved hours later or a pause for Portainer resume from the
stored state. After a central restart a parent never moves forward: it waits for its current
child, then takes the failure path of that step (design point 32).
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.backup import locks
from ferryway_central.backup.storage import StorageError
from ferryway_central.channel.protocol import clean_text
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Component,
    DefinitionVersion,
    Node,
    NodeInventory,
    NodeStatus,
    Operation,
    OperationStatus,
    PortainerMatch,
    Stack,
    StackStatus,
)
from ferryway_central.db.models_destinations import Repository, RepositoryStatus
from ferryway_central.db.models_operations import (
    LIVE_COPY_STATES,
    BackupCopy,
    CopyKind,
    CopyStatus,
    LockMode,
    LockResource,
    OperationStep,
    StepState,
)
from ferryway_central.db.models_restore import (
    ClaimKind,
    OriginAction,
    Restore,
    RestoreMode,
    RestoreState,
    StackKeyClaim,
    StackNodeHistory,
)
from ferryway_central.definitions import bundle as bundles
from ferryway_central.portainer import updates
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.recovery import hold
from ferryway_central.restores import model as m
from ferryway_central.restores import plan, remnants
from ferryway_central.restores.alerting import StackRef
from ferryway_central.restores.children import ACTIVE, FINAL, ChildLifecycle, failure_code
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

log = logging.getLogger(__name__)
SYSTEM = audit.SYSTEM
SWEEP_EVERY = timedelta(seconds=2)
_BACKUP_ACTIVE = ("pending", "sent", "running", "unknown")
_FORWARD_STEPS = frozenset(("volumes", "images", "stop", "data", "recreate"))
"""Steps whose child moves the run forward (never sent after a central restart, point 32)."""


class RestoreRefusedError(StackError):
    """A request that cannot be accepted; ``code`` and ``status`` for the API."""


class _ClosingError(Exception):
    """The central is stopping: a step that waits ends there, without a change (the next
    start resumes from the stored state, point 32)."""


def _live(copy: BackupCopy) -> bool:
    """A copy a restore can read: stage 9 keeps forgotten and missing rows for a while."""
    return copy.status in LIVE_COPY_STATES


def _uuid(text: Any) -> UUID | None:
    try:
        return UUID(str(text))
    except ValueError:
        return None


Confirm = Callable[[AsyncSession, Restore, Operation], Awaitable[None]]


async def open_copies(db: AsyncSession, repository_id: UUID) -> list[UUID]:
    """Copies chosen by restores whose parent has started and is not final (stage 9 keeps
    them, also while a restore waits for Portainer with its locks released). A draft protects
    nothing: ``start`` reports ``copy_gone`` once retention has marked the copy."""
    rows = await db.scalars(
        select(Restore.copy_id)
        .join(Operation, Operation.id == Restore.operation_id)
        .where(
            Restore.repository_id == repository_id,
            Restore.copy_id.is_not(None),
            Operation.status.in_(_BACKUP_ACTIVE),
        )
    )
    return [c for c in rows if c is not None]


class OpenRestoreCopies:
    """``Runtime.copies_in_use`` (stage 9 :class:`~ferryway_central.maintenance.hooks.CopiesInUse`)
    on top of :func:`open_copies`: retention never forgets a copy a started restore uses."""

    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
        return set(await open_copies(db, repository_id))


async def migration_open_refusal(db: AsyncSession, stack_id: UUID) -> None:
    """Phase 2 (P28): restores of a stack are refused while a migration of it is open, also
    while it waits for its confirmation."""
    from ferryway_central.db.models_migration import FINAL_STATES, StackMigration

    if await db.scalar(
        select(StackMigration.id).where(
            StackMigration.stack_id == stack_id, StackMigration.state.notin_(FINAL_STATES)
        )
    ):
        raise RestoreRefusedError(
            "a migration of this stack is open: confirm it or go back first", code="migration_open"
        )


def _network_differs(have: dict[str, Any], want: dict[str, Any]) -> bool:
    """An existing network differs from the copy's (preflight ``networks``, red): driver,
    subnets, gateways or parent interface (macvlan/ipvlan). The copy's description holds the
    subnets as Docker inspects them, also those Docker chose itself; only settings the copy
    leaves empty are not compared."""
    if have.get("driver") and have.get("driver") != want["driver"]:
        return True
    pools = [p for p in have.get("ipam") or [] if isinstance(p, dict)]
    if want["ipam"]:
        if {str(p.get("subnet") or "") for p in pools} != {p["subnet"] for p in want["ipam"]}:
            return True
        gateways = {p["gateway"] for p in want["ipam"] if p["gateway"]}
        if gateways and not gateways <= {str(p.get("gateway") or "") for p in pools}:
            return True
    parent = str(want["options"].get("parent") or "")
    return bool(parent) and parent != str(have.get("parent") or "")


@dataclass(frozen=True)
class _PortainerNames:
    """Portainer's answer about the stack name of a plan, for the checks numbered ``gen``."""

    gen: int | None
    answer: Literal["not_expressible", "unreachable", "here", "elsewhere", "free"]
    name: str = ""


def _asks_portainer(r: Restore) -> bool:
    return r.mode == RestoreMode.FULL_STACK.value and r.recreate_route == "portainer"


class RestoreService(ChildLifecycle):
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.progress: dict[UUID, dict[str, Any]] = {}
        self._child_ids: set[UUID] = set()
        self._resynced: dict[UUID, UUID] = {}
        self._log_last: dict[UUID, int] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._locks: dict[UUID, asyncio.Lock] = {}
        self._last_purge: datetime | None = None
        self._closing = False
        self._sweeping: asyncio.Future[None] | None = None
        self._held_remnants: dict[UUID, datetime] = {}
        """Remnants alerted but left running while the central is held (stage 11): the
        notice is not repeated for an hour, as a stop that failed."""

    # --- tasks ------------------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        if self._closing:
            coro.close()  # the central is stopping: the sweep of the next start resumes
            return asyncio.ensure_future(asyncio.sleep(0))

        async def guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except _ClosingError:
                return
            except Exception:
                log.exception("restore task failed")

        wrapped = guard()
        task = asyncio.ensure_future(wrapped)
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                wrapped.close()
                coro.close()

        task.add_done_callback(done)
        return task

    async def idle(self, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._tasks and loop.time() < deadline:
            await asyncio.wait(set(self._tasks), timeout=0.05)

    async def close(self) -> None:
        """Stop the sweep and let running steps end before the database goes away: a step
        never waits for an agent while holding a transaction, and the waits end at once
        (``_ClosingError``). Only a step stuck past 10 s (a slow Portainer answer) is
        cancelled, and every task is awaited to its end."""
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
                log.exception("restore sweep failed")
            finally:
                if self._sweeping.done():
                    self._sweeping = None

    # --- helpers ----------------------------------------------------------------------------

    async def _bundle(self, db: AsyncSession, copy: BackupCopy | None) -> dict[str, Any] | None:
        """The copy's definition, decrypted in memory (never logged or returned)."""
        keys = self.runtime.keys
        if copy is None or copy.definition_version_id is None or keys is None:
            return None
        row = await db.get(DefinitionVersion, copy.definition_version_id)
        if row is None:
            return None
        try:
            return bundles.decrypt(keys, row)
        except Exception:
            log.warning("definition of copy %s could not be decrypted", copy.id)
            return None

    async def _inventory(self, db: AsyncSession, node_id: UUID) -> dict[str, Any]:
        row = await db.scalar(select(NodeInventory).where(NodeInventory.node_id == node_id))
        return dict(row.content) if row is not None else {}

    async def _ref(self, db: AsyncSession, r: Restore, node_id: UUID | None) -> StackRef:
        stack = await db.get(Stack, r.stack_id)
        node = await db.get(Node, node_id) if node_id else None
        return StackRef(
            stack_id=r.stack_id,
            stack_name=stack.name if stack else None,
            node_id=node_id,
            node_name=node.name if node else None,
            restore_id=r.id,
            operation_id=r.operation_id,
        )

    def _connected(self, node_id: UUID | None) -> bool:
        return node_id is not None and self.runtime.channels.get(node_id) is not None

    async def _repository_url(self, db: AsyncSession, repo: Repository) -> str:
        return await settings_store.repository_url(db, repo.destination_id, repo.id)

    @staticmethod
    def _check_index(r: Restore) -> dict[str, dict[str, Any]]:
        return {c["id"]: c for c in (r.preflight or {}).get("checks", [])}

    # --- plans ------------------------------------------------------------------------------

    async def create_plan(
        self,
        *,
        stack_id: UUID,
        copy_id: UUID,
        mode: str,
        target_node_id: UUID | None,
        requested_by: str,
        items: list[dict[str, Any]] | None = None,
        route: str | None = None,
    ) -> UUID:
        """A draft plan with default items; the checks start at once."""
        now = utcnow()
        if mode not in {x.value for x in RestoreMode}:
            raise RestoreRefusedError("unknown restore mode", code="invalid_mode", status=422)
        async with self.runtime.session_factory() as db:
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.deleted_at is not None:
                raise RestoreRefusedError("stack not found", code="not_found", status=404)
            copy = await db.get(BackupCopy, copy_id)
            if (
                copy is None
                or copy.stack_id != stack_id
                or not _live(copy)
                or copy.hot  # phase 2: a hot pre-copy is never offered (design point 28)
                or copy.kind == CopyKind.IMAGE.value
            ):
                raise RestoreRefusedError("copy not found", code="copy_gone", status=404)
            await migration_open_refusal(db, stack_id)
            if copy.definition_only and mode != RestoreMode.FULL_STACK.value:
                # Owner decision of 11 Dec: such a copy recreates the stack, it has no data.
                raise RestoreRefusedError(
                    "this copy holds the definition only: restore the whole stack",
                    code="definition_only_copy",
                    status=422,
                )
            if mode == RestoreMode.IN_PLACE.value:
                target_node_id = stack.node_id
            if target_node_id is None:
                raise RestoreRefusedError("choose a target node", code="target_missing", status=422)
            if mode == RestoreMode.FULL_STACK.value and target_node_id == stack.node_id:
                raise RestoreRefusedError(
                    "a full restore goes to another node", code="same_node", status=422
                )
            node = await db.get(Node, target_node_id)
            if node is None or node.deleted_at is not None:
                raise RestoreRefusedError("node not found", code="not_found", status=404)
            backup_op = await db.get(Operation, copy.operation_id) if copy.operation_id else None
            copied = plan.copy_items(copy.manifest, (backup_op.params or {}) if backup_op else {})
            inventory = await self._inventory(db, target_node_id)
            volumes = {str(v.get("name")) for v in inventory.get("volumes") or []}
            tz = await settings_store.get(db, settings_store.TIMEZONE)
            default = plan.default_items(mode, stack.name, copied, volumes, plan.suffix(now, tz))
            chosen = self._merge_items(default, items)
            bundle = await self._bundle(db, copy)
            r = Restore(
                state=RestoreState.DRAFT.value,
                mode=mode,
                stack_id=stack_id,
                copy_id=copy_id,
                repository_id=copy.repository_id,
                data_snapshot_id=copy.data_snapshot_id,
                meta_snapshot_id=copy.meta_snapshot_id,
                source_node_id=stack.node_id,
                target_node_id=target_node_id,
                created_by=requested_by,
                created_at=now,
                expires_at=now + m.DRAFT_LIFETIME,
                items=chosen,
                accepted_warnings=[],
                expected_key=stack.key,
                result={},
            )
            if mode == RestoreMode.FULL_STACK.value:
                r.recreate_route, r.route_reason = await self._choose_route(
                    db, node, stack.kind, bundle, route
                )
            db.add(r)
            await db.flush()
            await audit.record(
                db,
                action="restore.plan",
                actor=_uuid(requested_by) or SYSTEM,
                target=f"stack:{stack_id}",
                detail={
                    "restore": str(r.id),
                    "mode": mode,
                    "copy": str(copy_id),
                    "target_node": str(target_node_id),
                },
            )
            rid = r.id
            await db.commit()
        await self.run_checks(rid)
        return rid

    @staticmethod
    def _merge_items(
        default: list[dict[str, Any]], chosen: list[dict[str, Any]] | None
    ) -> list[dict[str, Any]]:
        """Apply the user's choices (selection, new names, create switch) to the defaults;
        sources come from the copy only."""
        if not chosen:
            return default
        by_source = {(c.get("source"), c.get("kind")): c for c in chosen if isinstance(c, dict)}
        out = []
        for row in default:
            c = by_source.get((row["source"], row["kind"]))
            if c is None:
                c = next((x for x in chosen if x.get("source") == row["source"]), None)
            new = dict(row)
            if c is not None:
                if "selected" in c:
                    new["selected"] = bool(c["selected"])
                if "create" in c and row["kind"] == "volume" and not row.get("recreate_only"):
                    new["create"] = bool(c["create"])
                # New names only for the new volumes of mode 2 (elsewhere the target is the
                # copy's own name: a rename would write into another volume).
                renamable = row["kind"] == "bind_to_volume" or (
                    row["kind"] == "volume" and row["create"] and row["target"] != row["source"]
                )
                if c.get("target") and renamable:
                    new["target"] = str(c["target"])[:128]
            out.append(new)
        return out

    async def _choose_route(
        self,
        db: AsyncSession,
        node: Node,
        stack_kind: str,
        bundle: dict[str, Any] | None,
        wanted: str | None,
    ) -> tuple[str, str | None]:
        """The recreate route (design point 12): Portainer when the arrival node is linked to
        a registered instance that answered its last test and the copy can be expressed as a
        Portainer string stack; otherwise the agent (Compose files, else the description)."""
        agent = plan.agent_route(bundle)
        if wanted in ("agent_compose", "agent_description"):
            if wanted == "agent_compose" and agent != "agent_compose":
                return "agent_description", "compose_files_incomplete"
            return wanted, "chosen"
        linked = (
            node.portainer_match == PortainerMatch.MATCHED.value
            and node.portainer_instance_id is not None
            and node.portainer_endpoint_id is not None
        )
        if not linked:
            return agent, None
        possible, reason, _body = plan.portainer_route(bundle, stack_kind)
        if not possible:
            return agent, reason
        return "portainer", None

    async def update_plan(
        self,
        restore_id: UUID,
        *,
        items: list[dict[str, Any]] | None = None,
        route: str | None = None,
    ) -> None:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None:
                raise RestoreRefusedError("restore not found", code="not_found", status=404)
            if r.state not in (RestoreState.DRAFT.value, RestoreState.READY.value):
                raise RestoreRefusedError("the plan can no longer be changed", code="not_draft")
            if items is not None:
                r.items = self._merge_items([dict(x) for x in r.items], items)
            if route is not None and r.mode == RestoreMode.FULL_STACK.value:
                node = await db.get(Node, r.target_node_id)
                stack = await db.get(Stack, r.stack_id)
                copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
                assert node is not None and stack is not None
                r.recreate_route, r.route_reason = await self._choose_route(
                    db, node, stack.kind, await self._bundle(db, copy), route
                )
            await db.commit()
        await self.run_checks(restore_id)

    # --- preflight --------------------------------------------------------------------------

    async def run_checks(self, restore_id: UUID) -> None:
        """Start the checks: cancel running ones of the plan, then (in a task) fresh
        inventories and the agent checks; the evaluation follows their results."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None:
                raise RestoreRefusedError("restore not found", code="not_found", status=404)
            if r.state not in (
                RestoreState.DRAFT.value,
                RestoreState.READY.value,
                RestoreState.CHECKING.value,
            ):
                raise RestoreRefusedError("the plan can no longer be checked", code="not_draft")
            old = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.restore_id == restore_id,
                        Operation.parent_id.is_(None),
                        Operation.status.in_(ACTIVE),
                    )
                )
            )
            # A generation: checks started earlier for this plan create no child any more.
            gen = int((r.preflight or {}).get("gen") or 0) + 1
            r.state = RestoreState.CHECKING.value
            r.preflight = {"checks": [], "children": {}, "pending": True, "gen": gen}
            r.preflight_at = None
            await db.commit()
        for op_id in old:
            await self.cancel_child(op_id)
        self.spawn(self._preflight(restore_id, gen))

    async def _wait_final(self, op_id: UUID, timeout: timedelta) -> str | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout.total_seconds()
        pause = 0.05
        while loop.time() < deadline:
            if self._closing:
                raise _ClosingError
            async with read_session(self.runtime.session_factory) as db:  # a poll never queues
                status: str | None = await db.scalar(
                    select(Operation.status).where(Operation.id == op_id)
                )
            if status is None or status in FINAL:
                return status
            await asyncio.sleep(pause)
            pause = min(1.0, pause * 2)
        return None

    async def _fresh_inventory(
        self, node_id: UUID | None, timeout: timedelta = m.INVENTORY_FRESH
    ) -> bool:
        """Ask the node for an inventory and wait for it (3 minutes at most by default)."""
        ops = self.runtime.ops
        if ops is None or node_id is None or not self._connected(node_id):
            return False
        from ferryway_central.operations.dispatcher import OperationRefusedError

        try:
            op_id = await ops.request_inventory(node_id, SYSTEM)
        except OperationRefusedError:
            return False
        return await self._wait_final(op_id, timeout) == OperationStatus.SUCCEEDED.value

    async def _preflight(self, restore_id: UUID, gen: int = 0) -> None:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            if r is None:
                return
            target, origin, mode = r.target_node_id, r.source_node_id, r.mode
        reads = [self._fresh_inventory(target)]
        if mode == RestoreMode.FULL_STACK.value and origin is not None:
            reads.append(self._fresh_inventory(origin))
        await asyncio.gather(*reads)
        now = utcnow()
        created: list[UUID] = []
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None or r.state != RestoreState.CHECKING.value:
                return
            if int((r.preflight or {}).get("gen") or 0) != gen:
                return  # newer checks were started meanwhile
            children: dict[str, str] = {}
            base = {"repository_id": str(r.repository_id) if r.repository_id else None}
            if self._connected(r.target_node_id) and r.repository_id is not None:
                items = self._data_items(r, for_check=True)
                if items:
                    op = await self.create_child(
                        db,
                        type_=m.TYPE_DATA_CHECK,
                        node_id=r.target_node_id,
                        stack_id=r.stack_id,
                        restore_id=r.id,
                        parent_id=None,
                        requested_by=r.created_by,
                        params={
                            **base,
                            "items": items,
                            "stack_key": r.expected_key
                            if r.mode == RestoreMode.IN_PLACE.value
                            else "",
                            "snapshot_id": r.data_snapshot_id,
                            "overwrite_nonempty": False,
                        },
                        now=now,
                    )
                    children["targets"] = str(op.id)
                    created.append(op.id)
                if r.mode == RestoreMode.FULL_STACK.value and r.meta_snapshot_id:
                    op = await self.create_child(
                        db,
                        type_=m.TYPE_IMAGES_CHECK,
                        node_id=r.target_node_id,
                        stack_id=r.stack_id,
                        restore_id=r.id,
                        parent_id=None,
                        requested_by=r.created_by,
                        params={**base, "meta_snapshot_id": r.meta_snapshot_id, "pull": True},
                        now=now,
                    )
                    children["images"] = str(op.id)
                    created.append(op.id)
                    if r.recreate_route in ("agent_compose", "agent_description"):
                        op = await self.create_child(
                            db,
                            type_=m.TYPE_STACK_CHECK,
                            node_id=r.target_node_id,
                            stack_id=r.stack_id,
                            restore_id=r.id,
                            parent_id=None,
                            requested_by=r.created_by,
                            params={
                                **base,
                                "meta_snapshot_id": r.meta_snapshot_id,
                                "source": r.recreate_route,
                                "confirm_overwrite_files": r.confirm_overwrite_files,
                                "pull": False,
                            },
                            now=now,
                        )
                        children["recreate"] = str(op.id)
                        created.append(op.id)
            # "started": the children exist; until then the sweep does not evaluate.
            r.preflight = {
                "checks": [],
                "children": children,
                "pending": True,
                "started": True,
                "gen": gen,
            }
            await db.commit()
        for op_id in created:
            self.kick_child(op_id)
        if not created:
            await self.evaluate(restore_id)

    def _data_items(self, r: Restore, *, for_check: bool = False) -> list[dict[str, Any]]:
        """``RestoreDataItem``s of the plan (safe: names and paths)."""
        out: list[dict[str, Any]] = []
        for it in r.items:
            if not it.get("selected", True) or it.get("recreate_only"):
                continue
            kind = it["kind"]
            if kind == "volume":
                row = {"kind": "volume", "source": it["source"], "target": it["target"]}
            elif kind == "bind":
                row = {"kind": "bind", "source": it["source"], "target": ""}
            elif kind == "bind_to_volume":
                row = {"kind": "bind_to_volume", "source": it["source"], "target": it["target"]}
            else:
                continue
            if (
                r.mode == RestoreMode.FULL_STACK.value
                and not for_check
                and it.get("overwrite_confirmed")
            ):
                row["overwrite_nonempty"] = True  # mode 3: ticked at the start (point 20)
            out.append(row)
        return out

    def _written_targets(self, r: Restore) -> list[str]:
        """What a run writes: the target of each data item (a bind's host path), as the
        partial-write alert records and compares them."""
        return sorted({it["target"] or it["source"] for it in self._data_items(r)})

    def _writes_every_item(self, r: Restore) -> bool:
        """Every data item of the copy is selected (nothing left out by the user)."""
        return all(
            it.get("selected", True)
            for it in r.items
            if not it.get("recreate_only") and it.get("kind") in ("volume", "bind")
        )

    async def evaluate(self, restore_id: UUID) -> None:
        """Turn inventories, catalog and check results into the preflight list (levels red,
        yellow, green; message keys and safe parameters only)."""
        while not await self._evaluate(restore_id, await self._ask_portainer(restore_id)):
            pass  # the checks started again while Portainer answered: ask for the new plan

    async def _evaluate(self, restore_id: UUID, names: "_PortainerNames | None") -> bool:
        """One evaluation with Portainer's answer ``names``; False when that answer is not for
        the checks as they are now."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None or r.state != RestoreState.CHECKING.value:
                return True
            if not (r.preflight or {}).get("started"):
                return True
            children = (r.preflight or {}).get("children", {})
            results: dict[str, Operation] = {}
            for check_id, op_text in children.items():
                op = await db.get(Operation, UUID(op_text))
                if op is None:
                    continue
                if op.status not in FINAL:
                    return True  # still running: evaluated after its result
                results[check_id] = op
            if _asks_portainer(r) and (
                names is None or names.gen != (r.preflight or {}).get("gen")
            ):
                return False
            checks = await self._checks(db, r, results, names)
            r.preflight = {
                "checks": checks,
                "children": children,
                "pending": False,
                "gen": (r.preflight or {}).get("gen"),
            }
            r.preflight_at = now
            r.state = RestoreState.READY.value
            await db.commit()
        return True

    async def _checks(
        self,
        db: AsyncSession,
        r: Restore,
        results: dict[str, Operation],
        names: "_PortainerNames | None",
    ) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []

        def add(check_id: str, level: str, key: str, **params: Any) -> None:
            checks.append({"id": check_id, "level": level, "key": key, "params": params})

        mode = r.mode
        stack = await db.get(Stack, r.stack_id)
        copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
        target = await db.get(Node, r.target_node_id)
        origin = await db.get(Node, r.source_node_id) if r.source_node_id else None
        bundle = await self._bundle(db, copy)
        desc = plan.description(bundle)
        inv = await self._inventory(db, r.target_node_id)
        add("role", "green", "restore.checks.role")
        # copy
        if copy is None or not _live(copy):
            add("copy", "red", "restore.checks.copy_gone")
        elif mode == RestoreMode.FULL_STACK.value and copy.status != CopyStatus.OK.value:
            add("copy", "red", "restore.checks.copy_meta_pending")
        elif not copy.complete:
            add(
                "copy", "yellow", "restore.checks.copy_incomplete", unreadable=copy.unreadable_count
            )
        else:
            add("copy", "green", "restore.checks.copy_ok")
        # repository
        repo = await db.get(Repository, r.repository_id) if r.repository_id else None
        if repo is None or repo.status not in (
            RepositoryStatus.READY.value,
            RepositoryStatus.CHECK_FAILED.value,
        ):
            add(
                "repository",
                "red",
                "restore.checks.repository_unusable",
                status=repo.status if repo else "missing",
            )
        elif repo.status == RepositoryStatus.CHECK_FAILED.value:
            add("repository", "yellow", "restore.checks.repository_check_failed")
        else:
            add("repository", "green", "restore.checks.repository_ok")
        # stack busy
        other = await db.scalar(
            select(func.count())
            .select_from(Operation)
            .where(
                Operation.stack_id == r.stack_id,
                Operation.type == m.TYPE_RESTORE,
                Operation.status.in_(_BACKUP_ACTIVE),
            )
        )
        backups = list(
            await db.scalars(
                select(Operation.status).where(
                    Operation.stack_id == r.stack_id,
                    Operation.type == "backup",
                    Operation.status.in_(_BACKUP_ACTIVE),
                )
            )
        )
        if other:
            add("stack_busy", "red", "restore.checks.restore_open")
        elif "unknown" in backups:
            add("stack_busy", "red", "restore.checks.backup_unknown")
        elif backups:
            add("stack_busy", "yellow", "restore.checks.backup_waiting")
        else:
            add("stack_busy", "green", "restore.checks.stack_free")
        # target node
        outdated = any((op.failure_reason == "agent_outdated") for op in results.values())
        if (
            target is None
            or target.status != NodeStatus.ACTIVE.value
            or not self._connected(target.id)
        ):
            add(
                "target_node",
                "red",
                "restore.checks.node_unavailable",
                node=target.name if target else None,
            )
        elif (
            outdated
            and "images" in results
            and results["images"].failure_reason == "agent_outdated"
        ):
            add("target_node", "red", "restore.checks.agent_outdated", node=target.name)
        else:
            add("target_node", "green", "restore.checks.node_ok", node=target.name)
        # items
        selected = [it for it in r.items if it.get("selected", True)]
        if copy is not None and copy.definition_only and not self._data_items(r):
            # Owner decision of 11 Dec: the stack is recreated from its definition, no data.
            add("items", "green", "restore.checks.definition_only")
        elif not selected:
            add("items", "red", "restore.checks.nothing_selected")
        else:
            missing = [it["source"] for it in selected if mode == "in_place" and it.get("create")]
            if missing:
                add("items", "yellow", "restore.checks.volumes_created", volumes=missing)
            else:
                add("items", "green", "restore.checks.items_ok", count=len(selected))
        if mode == RestoreMode.IN_PLACE.value:
            await self._check_in_place(db, r, stack, inv, add)
        if mode == RestoreMode.NEW_VOLUMES.value:
            volumes = {str(v.get("name")) for v in inv.get("volumes") or []}
            targets = [it["target"] for it in selected]
            bad = [t for t in targets if t in volumes or not plan.VOLUME_NAME.match(t)]
            twice = sorted({t for t in targets if targets.count(t) > 1})
            if bad or twice:
                add(
                    "new_names", "red", "restore.checks.names_taken", names=sorted(set(bad + twice))
                )
            else:
                add("new_names", "green", "restore.checks.names_free")
        if mode == RestoreMode.FULL_STACK.value:
            await self._check_full(db, r, stack, target, origin, desc, inv, results, names, add)
        # targets: restore.data.check
        op = results.get("targets")
        if op is not None:
            self._check_targets(r, op, add)
        elif "targets" not in [c["id"] for c in checks] and self._data_items(r):
            add("targets", "yellow", "restore.checks.not_checked")
        return checks

    async def _check_in_place(
        self,
        db: AsyncSession,
        r: Restore,
        stack: Stack | None,
        inv: dict[str, Any],
        add: Callable[..., None],
    ) -> None:
        containers: list[dict[str, Any]] = []
        for s in inv.get("stacks") or []:
            if s.get("key") == r.expected_key:
                containers = s.get("containers") or []
        if stack is None or stack.status != StackStatus.PRESENT.value or not containers:
            add("safety_copy", "red", "restore.checks.safety_copy_impossible")
        elif self._data_items(r) and not any(await self._stack_data(db, stack.id)):
            # Every volume and bind folder of the stack is excluded now: the safety copy would
            # hold the definition only and could not undo the write (owner decision of 11 Dec).
            # The user may skip it on purpose; the run-time guard stays as a backstop.
            add("safety_copy", "red", "restore.checks.safety_copy_impossible")
        else:
            add("safety_copy", "green", "restore.checks.safety_copy_ok")
        # A target used by a container outside the stack (specification).
        names = {c.get("name") for c in containers}
        targets = {it["target"] or it["source"] for it in r.items if it.get("selected", True)}
        users = []
        for s in inv.get("stacks") or []:
            for c in s.get("containers") or []:
                if c.get("name") in names:
                    continue
                for mt in c.get("mounts") or []:
                    if mt.get("source") in targets:
                        users.append(str(c.get("name")))
        if users:
            add(
                "outside_users", "red", "restore.checks.used_outside", containers=sorted(set(users))
            )
        else:
            add("outside_users", "green", "restore.checks.not_used_outside")

    @staticmethod
    async def _stack_data(db: AsyncSession, stack_id: UUID) -> tuple[list[str], list[str]]:
        """The volumes and bind folders a backup of the stack would copy now."""
        from ferryway_central.backup.service import included_data

        comps = await db.scalars(
            select(Component).where(Component.stack_id == stack_id, Component.present.is_(True))
        )
        return included_data(list(comps))

    async def _check_full(
        self,
        db: AsyncSession,
        r: Restore,
        stack: Stack | None,
        target: Node | None,
        origin: Node | None,
        desc: dict[str, Any],
        inv: dict[str, Any],
        results: dict[str, Operation],
        portainer: "_PortainerNames | None",
        add: Callable[..., None],
    ) -> None:
        reachable = (
            origin is not None
            and origin.status == NodeStatus.ACTIVE.value
            and self._connected(origin.id)
        )
        if not reachable:
            add(
                "origin",
                "yellow",
                "restore.checks.origin_unreachable",
                node=origin.name if origin else None,
            )
        else:
            assert origin is not None
            add("origin", "green", "restore.checks.origin_reachable", node=origin.name)
            oinv = await self._inventory(db, origin.id)
            running = [
                c.get("name")
                for s in oinv.get("stacks") or []
                if s.get("key") == r.expected_key
                for c in s.get("containers") or []
                if c.get("state") == "running"
            ]
            if running:
                add("origin_running", "yellow", "restore.checks.origin_running", node=origin.name)
        # names on the arrival node
        clash: list[str] = []
        live = {s.get("key") for s in inv.get("stacks") or []}
        if r.expected_key in live:
            clash.append(r.expected_key or "")
        existing = {
            str(c.get("name")) for s in inv.get("stacks") or [] for c in s.get("containers") or []
        }
        clash += [n for n in plan.container_names(desc) if n in existing]
        claim = await db.scalar(
            select(StackKeyClaim.id).where(
                StackKeyClaim.node_id == r.target_node_id,
                StackKeyClaim.key == r.expected_key,
                StackKeyClaim.closed_at.is_(None),
                StackKeyClaim.restore_id != r.id,
            )
        )
        missing_stack = await db.scalar(
            select(Stack.id).where(
                Stack.node_id == r.target_node_id,
                Stack.key == r.expected_key,
                Stack.deleted_at.is_(None),
            )
        )
        if clash or claim or missing_stack:
            add(
                "names",
                "red",
                "restore.checks.names_exist",
                names=sorted(set(clash)) or [r.expected_key],
            )
        else:
            add("names", "green", "restore.checks.names_free")
        # images
        op = results.get("images")
        if op is not None:
            res = op.result or {}
            images = res.get("images") or []
            bad = [i.get("reference") for i in images if i.get("state") == "unavailable"]
            differ = [i.get("reference") for i in images if i.get("differs_from_copy")]
            if op.status != OperationStatus.SUCCEEDED.value and not images:
                add("images", "red", "restore.checks.images_failed", code=op.failure_reason)
            elif bad:
                add("images", "red", "restore.checks.images_unavailable", images=bad)
            elif differ:
                add("images", "yellow", "restore.checks.images_differ", images=differ)
            else:
                add("images", "green", "restore.checks.images_ok", count=len(images))
        # recreate
        op = results.get("recreate")
        if _asks_portainer(r):
            assert portainer is not None  # asked before this transaction (_evaluate)
            self._portainer_preflight(portainer, add)
        elif op is not None:
            res = op.result or {}
            code = failure_code(res) if op.status != OperationStatus.SUCCEEDED.value else "none"
            if op.failure_reason == "agent_outdated":
                add("recreate", "yellow", "restore.checks.not_available")
            elif code == "unsafe_setting":
                add(
                    "recreate",
                    "red",
                    "restore.checks.unsafe_settings",
                    settings=list(res.get("unsafe_settings") or [])[:50],
                )
            elif code == "stack_exists":
                add(
                    "recreate",
                    "red",
                    "restore.checks.stack_exists",
                    names=list(res.get("conflicts") or [])[:50],
                )
            elif res.get("files_differ"):
                add(
                    "recreate",
                    "yellow",
                    "restore.checks.files_differ",
                    files=list(res.get("files_differ") or [])[:50],
                )
            elif code not in ("none", "files_differ"):
                add("recreate", "red", "restore.checks.recreate_refused", code=code)
            elif r.route_reason and r.route_reason != "chosen":
                add("recreate", "yellow", "restore.checks.route_fallback", reason=r.route_reason)
            else:
                add("recreate", "green", "restore.checks.recreate_ok", route=r.recreate_route)
        # networks
        needed = plan.networks_needed(desc, r.recreate_route or "agent_description")
        nets = {str(n.get("name")): n for n in inv.get("networks") or []}
        conflict, labels_only = [], []
        for name in needed:
            have = nets.get(name)
            if have is None:
                continue
            if _network_differs(have, plan.network_spec(desc, name)):
                conflict.append(name)
            else:
                labels_only.append(name)
        if conflict:
            add("networks", "red", "restore.checks.network_conflict", networks=conflict)
        elif labels_only:
            add("networks", "green", "restore.checks.networks_existing", networks=labels_only)
        else:
            add("networks", "green", "restore.checks.networks_ok", count=len(needed))
        # ports
        published = {
            (int(p.get("host_port") or 0), str(p.get("protocol") or "tcp"))
            for s in inv.get("stacks") or []
            for c in s.get("containers") or []
            if c.get("state") == "running"
            for p in c.get("ports") or []
        }
        taken = [
            p["port"] for p in plan.published_ports(desc) if (p["port"], p["protocol"]) in published
        ]
        if taken:
            add("ports", "yellow", "restore.checks.ports_taken", ports=taken)
        # architecture
        copied = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
        copy_node = await db.get(Node, copied.node_id) if copied and copied.node_id else None
        if (
            copy_node is not None
            and target is not None
            and copy_node.architecture
            and target.architecture
            and copy_node.architecture != target.architecture
        ):
            add(
                "architecture",
                "yellow",
                "restore.checks.architecture_differs",
                copy=copy_node.architecture,
                target=target.architecture,
            )

    def _check_targets(self, r: Restore, op: Operation, add: Callable[..., None]) -> None:
        res = op.result or {}
        if op.failure_reason == "agent_outdated":
            add("targets", "yellow", "restore.checks.not_available")
            return
        code = failure_code(res) if op.status != OperationStatus.SUCCEEDED.value else "none"
        if code not in ("none", "volume_missing", "target_not_empty"):
            add(
                "targets",
                "red",
                "restore.checks.target_refused",
                code=code,
                detail=clean_text(str(res.get("detail") or ""), 200),
            )
            return
        items = res.get("items") or []
        nonempty = [
            i.get("target") or i.get("source")
            for i in items
            if not i.get("was_empty") and i.get("failure") != "volume_missing"
        ]
        if r.mode == RestoreMode.FULL_STACK.value and nonempty:
            add("targets", "yellow", "restore.checks.targets_not_empty", targets=nonempty)
        elif r.mode == RestoreMode.NEW_VOLUMES.value and nonempty:
            add("targets", "red", "restore.checks.targets_exist", targets=nonempty)
        else:
            add("targets", "green", "restore.checks.targets_ok", count=len(items))

    # --- start ------------------------------------------------------------------------------

    async def start(
        self,
        restore_id: UUID,
        *,
        actor: str,
        name: str | None,
        skip_safety_copy: bool,
        confirm_nonempty: list[str],
        confirm_overwrite_files: bool,
        accept_warnings: list[str],
        confirm: Confirm | None = None,
    ) -> UUID:
        """Create the parent (``pending``); refused with a code, nothing spent, when the plan
        is not ready, stale, red, unconfirmed, or the stack busy. ``confirm`` runs in the
        transaction that creates the parent (the API spends the step-up code and audits)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None:
                raise RestoreRefusedError("restore not found", code="not_found", status=404)
            if r.state != RestoreState.READY.value:
                raise RestoreRefusedError(
                    "the checks have not finished; wait or check again", code="preflight_stale"
                )
            if r.preflight_at is None or now - r.preflight_at > m.PREFLIGHT_VALID:
                raise RestoreRefusedError(
                    "the checks are older than 30 minutes; check again", code="preflight_stale"
                )
            stack = await db.get(Stack, r.stack_id)
            if stack is None or stack.deleted_at is not None:
                raise RestoreRefusedError("stack not found", code="not_found", status=404)
            await migration_open_refusal(db, r.stack_id)
            if (
                r.mode in (RestoreMode.IN_PLACE.value, RestoreMode.FULL_STACK.value)
                and name != stack.name
            ):
                raise RestoreRefusedError(
                    "type the stack name exactly to confirm", code="name_mismatch", status=422
                )
            # Row lock (PostgreSQL): serialised with the retention forget's plan, which locks the
            # repository's copies; it either sees this restore started (and keeps the copy) or
            # has already marked the copy, which is then refused here.
            copy = await db.get(BackupCopy, r.copy_id, with_for_update=True) if r.copy_id else None
            if copy is None or not _live(copy):
                raise RestoreRefusedError(
                    "the copy was removed since the plan was made", code="copy_gone"
                )
            # A destination change moves the stack's copies and then forgets them on the old
            # destination: a restore started meanwhile would read snapshots about to go.
            from ferryway_central.moves.service import open_change

            if await open_change(db, r.stack_id) is not None:
                raise RestoreRefusedError(
                    "the stack's copies are moving to another destination; start the restore "
                    "when the move has finished",
                    code="destination_change_running",
                )
            # An undo plan restores the safety copy itself: its own safety copy stays skipped.
            undo_of = (r.result or {}).get("undo_of")
            checks = self._check_index(r)
            red = [
                c
                for c in checks.values()
                if c["level"] == "red"
                and not (c["id"] == "safety_copy" and (skip_safety_copy or undo_of))
            ]
            if red:
                raise RestoreRefusedError("some checks are red", code="checks_red")
            yellow = [c["id"] for c in checks.values() if c["level"] == "yellow"]
            unaccepted = [c for c in yellow if c not in accept_warnings]
            nonempty = list((checks.get("targets") or {}).get("params", {}).get("targets") or [])
            if (
                unaccepted
                or (
                    r.mode == RestoreMode.FULL_STACK.value
                    and not set(nonempty) <= set(confirm_nonempty)
                )
                or (
                    "recreate" in checks
                    and checks["recreate"]["key"].endswith("files_differ")
                    and not confirm_overwrite_files
                )
            ):
                raise RestoreRefusedError(
                    "confirm every warning and every non-empty target", code="unconfirmed"
                )
            unknown_backup = await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == r.stack_id,
                    Operation.type == "backup",
                    Operation.status == OperationStatus.UNKNOWN.value,
                )
            )
            if unknown_backup is not None:
                raise RestoreRefusedError(
                    "the outcome of a backup of this stack is unknown", code="outcome_unknown"
                )
            r.skip_safety_copy = (
                bool(skip_safety_copy or undo_of) and r.mode == RestoreMode.IN_PLACE.value
            )
            r.accepted_warnings = sorted(set(accept_warnings))
            r.confirm_overwrite_files = bool(confirm_overwrite_files)
            # New dicts (not changed in place: the JSON column would not see the change).
            r.items = [
                {**it, "overwrite_confirmed": True}
                if it.get("target") in confirm_nonempty or it.get("source") in confirm_nonempty
                else dict(it)
                for it in r.items
            ]
            parent = Operation(
                type=m.TYPE_RESTORE,
                node_id=r.target_node_id,
                stack_id=r.stack_id,
                status=OperationStatus.PENDING.value,
                requested_by=actor,
                params={
                    "restore_id": str(r.id),
                    "mode": r.mode,
                    "queue_deadline": (now + m.QUEUE_DEADLINE).isoformat(),
                },
                deadline_at=now + m.QUEUE_DEADLINE,
                created_at=now,
                restore_id=r.id,
            )
            db.add(parent)
            try:
                await db.flush()
            except IntegrityError:
                await db.rollback()
                raise RestoreRefusedError(
                    "another restore of this stack is open", code="restore_in_progress"
                ) from None
            for position, step in enumerate(m.STEPS[r.mode]):
                db.add(OperationStep(operation_id=parent.id, name=step, position=position))
            r.operation_id = parent.id
            r.state = RestoreState.STARTED.value
            r.result = {"undo_of": undo_of} if undo_of else {}
            if confirm is not None:
                await confirm(db, r, parent)
            parent_id = parent.id
            await db.commit()
        self.spawn(self.advance(restore_id))
        return parent_id

    # --- the parent's steps -----------------------------------------------------------------

    async def advance(self, restore_id: UUID) -> None:
        lock = self._locks.setdefault(restore_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            for _ in range(50):
                if not await self._advance_once(restore_id):
                    return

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

    async def _advance_once(self, restore_id: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            if r is None or r.operation_id is None:
                return False
            parent = await db.get(Operation, r.operation_id)
            if parent is None or parent.status in FINAL:
                return False
            status = parent.status
            inherited = await hold.inherited(self.runtime.recovery_hold, db, parent.created_at)
        if inherited:  # stage 11: open in the restored catalog, never moved by this central
            await self._close_inherited(restore_id)
            return False
        if status == OperationStatus.PENDING.value:
            return await self._begin(restore_id)
        if status != OperationStatus.RUNNING.value:
            return False
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            state = dict(r.result or {})
            current = _uuid(state.get("current")) if state.get("current") else None
            child = await db.get(Operation, current) if current else None
            parent = await db.get(Operation, r.operation_id)
            assert parent is not None
            cancel = parent.cancel_requested_at is not None
            handling = state.get("handling") or {}
        if r.phase == "waiting_portainer":
            return await self._portainer_wait(restore_id)
        if child is not None and child.status not in FINAL:
            if (
                cancel
                and not state.get("cancel_sent")
                and child.type not in (m.TYPE_STACK_START,)
                and r.step not in ("arrival_stop", "origin_start", "start")
            ):
                await self._patch(restore_id, cancel_sent=True)
                if child.type == "backup" and self.runtime.backups is not None:
                    with contextlib.suppress(Exception):
                        await self.runtime.backups.cancel(child.id)
                else:
                    await self.cancel_child(child.id)
            return False
        if child is not None:
            # The step it ends is noted with the clearing: were its handling to fail halfway
            # (the database is busy, the central stops), it is done again, never skipped.
            await self._patch(
                restore_id, current=None, handling={"child": str(child.id), "step": r.step}
            )
        elif handling:
            if handling.get("step") != r.step:
                await self._patch(restore_id, handling=None)  # handled: only the note was left
                return True
            async with self.runtime.session_factory() as db:
                child = await db.get(Operation, UUID(str(handling["child"])))
        if child is not None:
            # Every handler moves the step or ends the run; the volumes one clears the note.
            await self._on_child_done(restore_id, child)
            await self._patch(restore_id, handling=None)
            return True
        return await self._next(restore_id)

    async def _patch(self, restore_id: UUID, **values: Any) -> None:
        """Merge values into ``restore.result`` (the run's state bag)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None:
                return
            r.result = {**(r.result or {}), **values}
            await db.commit()

    async def _goto(
        self, db: AsyncSession, r: Restore, step: str, *, done: str | None = None
    ) -> None:
        assert r.operation_id is not None
        if done:
            await self._set_step(db, r.operation_id, done, StepState.DONE)
        r.step = step
        await self._set_step(db, r.operation_id, step, StepState.RUNNING)

    async def _safety_copy_repository(self, restore_id: UUID) -> UUID | None:
        """The repository the safety copy of an in-place restore will write to: the stack's
        current one, which differs from the restored copy's after a "keep" destination
        change. ``None`` without a safety copy, or when the stack has no usable destination
        (the safety copy then fails on its own)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            if r is None or r.mode != RestoreMode.IN_PLACE.value or r.skip_safety_copy:
                return None
            stack_id = r.stack_id
        try:
            ref = await self.runtime.backup_storage.repository_for(stack_id)
        except StorageError:
            return None
        repository_id: UUID = ref.id
        return repository_id

    async def _begin(self, restore_id: UUID) -> bool:
        """Leave ``waiting``: all locks in one transaction, the waiting backups of the stack
        skipped, the recheck, the reservation of the expected key (mode 3)."""
        now = utcnow()
        safety_repo = await self._safety_copy_repository(restore_id)
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            parent = await db.get(Operation, r.operation_id, with_for_update=True)
            if parent is None or parent.status != OperationStatus.PENDING.value:
                return False
            parent_id = parent.id
            if parent.cancel_requested_at is not None:
                await self._finish_db(db, r, parent, OperationStatus.CANCELLED, "cancelled", now)
                await db.commit()
                return False
            if parent.deadline_at <= now:
                await self._finish_db(db, r, parent, OperationStatus.SKIPPED, "queue_expired", now)
                await db.commit()
                return False
            unknown = await db.scalar(
                select(Operation.id).where(
                    Operation.stack_id == r.stack_id,
                    Operation.type == "backup",
                    Operation.status == OperationStatus.UNKNOWN.value,
                )
            )
            if unknown is not None:
                await self._finish_db(db, r, parent, OperationStatus.FAILED, "outcome_unknown", now)
                await db.commit()
                return False
            wanted = [(LockResource.NODE, r.target_node_id, LockMode.EXCLUSIVE)]
            origin_reachable = False
            if r.mode == RestoreMode.FULL_STACK.value and r.source_node_id is not None:
                node = await db.get(Node, r.source_node_id)
                origin_reachable = (
                    node is not None
                    and node.status == NodeStatus.ACTIVE.value
                    and node.deleted_at is None
                    and self._connected(node.id)
                )
                if origin_reachable:
                    wanted.append((LockResource.NODE, r.source_node_id, LockMode.EXCLUSIVE))
            if r.repository_id is not None:
                wanted.append((LockResource.REPOSITORY, r.repository_id, LockMode.SHARED))
            if safety_repo is not None and safety_repo != r.repository_id:
                # A copy kept on an older destination (owner decision of 11 Dec): the safety
                # copy goes to the stack's current repository, which the parent must hold.
                wanted.append((LockResource.REPOSITORY, safety_repo, LockMode.SHARED))
            if not await locks.try_acquire(db, parent.id, wanted):
                await db.rollback()
                return False
            skipped = await db.execute(
                update(Operation)
                .where(
                    Operation.stack_id == r.stack_id,
                    Operation.type == "backup",
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.parent_id.is_(None),
                )
                .values(
                    status=OperationStatus.SKIPPED.value,
                    finished_at=now,
                    failure_reason="restore_in_progress",
                    detail="skipped: a restore of the stack started",
                )
                .execution_options(synchronize_session=False)
            )
            if getattr(skipped, "rowcount", 0):
                await audit.record(
                    db,
                    action="backup.skipped",
                    target=f"stack:{r.stack_id}",
                    detail={"reason": "restore_in_progress", "restore": str(r.id)},
                )
            parent.status = OperationStatus.RUNNING.value
            parent.started_at = now
            r.result = {**(r.result or {}), "origin_reachable": origin_reachable}
            await self._set_step(db, parent.id, "recheck", StepState.RUNNING)
            r.step = "recheck"
            if r.mode == RestoreMode.FULL_STACK.value:
                db.add(
                    StackKeyClaim(
                        node_id=r.target_node_id,
                        key=r.expected_key or "",
                        stack_id=r.stack_id,
                        kind=ClaimKind.RESERVED.value,
                        restore_id=r.id,
                        created_at=now,
                    )
                )
                try:
                    await db.flush()
                except IntegrityError:
                    await db.rollback()
                    async with self.runtime.session_factory() as db2:
                        r2 = await db2.get(Restore, restore_id)
                        p2 = await db2.get(Operation, parent_id)
                        assert r2 is not None and p2 is not None
                        await self._finish_db(db2, r2, p2, OperationStatus.FAILED, "recheck", now)
                        await db2.commit()
                    return False
            await db.commit()
        if self.runtime.portainer_backups is not None:
            # As a migration step: a backup of Portainer in progress ends before the first stop.
            await self.runtime.portainer_backups.let_finish(r)
        # The recheck: fresh inventory of the target, then the fast checks on the central.
        fresh = await self._fresh_inventory(r.target_node_id)
        problem = await self._recheck(restore_id)
        if problem is None and not fresh:
            problem = "preflight_stale"  # the checks would run on a stale inventory
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            parent = await db.get(Operation, r.operation_id, with_for_update=True)
            assert parent is not None
            if problem is not None:
                await self._set_step(db, parent.id, "recheck", StepState.FAILED, problem)
                await self._finish_db(db, r, parent, OperationStatus.FAILED, problem, utcnow())
                await db.commit()
                return False
            first = {
                RestoreMode.IN_PLACE.value: "volumes" if r.skip_safety_copy else "safety_copy",
                RestoreMode.NEW_VOLUMES.value: "volumes",
                RestoreMode.FULL_STACK.value: "volumes",
            }[r.mode]
            if r.skip_safety_copy:
                await self._set_step(db, parent.id, "safety_copy", StepState.SKIPPED)
            await self._goto(db, r, first, done="recheck")
            r.result = {**(r.result or {}), "queue": None}
            await db.commit()
        return True

    async def _recheck(self, restore_id: UUID) -> str | None:
        """Fast checks right after the locks (design "Parent steps"): a red check now fails
        with nothing changed (``recheck``)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
            if copy is None or not _live(copy):
                return "copy_gone"
            if (
                copy.repository_id != r.repository_id
                or copy.data_snapshot_id != r.data_snapshot_id
                or (r.meta_snapshot_id is not None and copy.meta_snapshot_id != r.meta_snapshot_id)
            ):
                # The copy moved to another destination since the plan (a destination change
                # that raced the start): the plan's snapshots are gone or about to go.
                return "preflight_stale"
            repo = await db.get(Repository, r.repository_id) if r.repository_id else None
            if repo is None or repo.status not in (
                RepositoryStatus.READY.value,
                RepositoryStatus.CHECK_FAILED.value,
            ):
                return "recheck"
            node = await db.get(Node, r.target_node_id)
            if (
                node is None
                or node.status != NodeStatus.ACTIVE.value
                or not self._connected(node.id)
            ):
                return "recheck"
            stack = await db.get(Stack, r.stack_id)
            if stack is None or stack.deleted_at is not None:
                return "recheck"
            if r.mode == RestoreMode.IN_PLACE.value and stack.node_id != r.target_node_id:
                return "recheck"
            if r.mode == RestoreMode.FULL_STACK.value:
                if stack.node_id == r.target_node_id:
                    return "recheck"
                inv = await self._inventory(db, r.target_node_id)
                if any(s.get("key") == r.expected_key for s in inv.get("stacks") or []):
                    return "preflight_stale"
        return None

    # --- choosing and sending the next child ------------------------------------------------

    async def _new_child(
        self, restore_id: UUID, type_: str, node_id: UUID, params: dict[str, Any], **values: Any
    ) -> UUID:
        """Create the next operation; ``values`` go into the state bag in the same transaction."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            if type_ in m.READING_TYPES:
                params = {**params, "repository_id": str(r.repository_id)}
            op = await self.create_child(
                db,
                type_=type_,
                node_id=node_id,
                stack_id=r.stack_id,
                restore_id=r.id,
                parent_id=r.operation_id,
                requested_by=SYSTEM,
                params=params,
                now=now,
            )
            r.result = {
                **(r.result or {}),
                **values,
                "current": str(op.id),
                "children": [*((r.result or {}).get("children") or []), str(op.id)],
            }
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return op_id

    def _stack_key(self, r: Restore) -> str:
        return r.expected_key or ""

    async def _next(self, restore_id: UUID) -> bool:
        """No child is running: do the current step's work (create its next child or run its
        central part)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None and r.operation_id is not None
            parent = await db.get(Operation, r.operation_id)
            assert parent is not None
            state = dict(r.result or {})
            step = r.step or "recheck"
            cancel = parent.cancel_requested_at is not None
            stack = await db.get(Stack, r.stack_id)
            health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
            requested = None
            if step == "safety_copy":
                # Requested already, its id not stored (an error, a restart): that one goes on.
                requested = await db.scalar(
                    select(Operation.id).where(
                        Operation.parent_id == parent.id, Operation.type == "backup"
                    )
                )
        if requested is not None:
            await self._patch(
                restore_id,
                current=str(requested),
                children=[*(state.get("children") or []), str(requested)],
            )
            return True
        if (
            state.get("central_restarted")
            and not state.get("restart_handled")
            and step not in ("arrival_stop", "origin_start")  # on the failure path already
        ):
            return await self._fail_path(restore_id, "central_restarted")
        if (
            cancel
            and not state.get("cancel_handled")
            and step
            not in (
                "start",
                "arrival_stop",
                "origin_start",
                "switch",
                "close",
            )
        ):
            await self._patch(restore_id, cancel_handled=True)
            return await self._fail_path(restore_id, "cancelled")
        mode = r.mode
        if step == "safety_copy":
            backups = self.runtime.backups
            if backups is None:
                return await self._fail(restore_id, "safety_copy_failed")
            try:
                op_id, _queued = await backups.request(
                    r.stack_id,
                    SYSTEM,
                    kind=CopyKind.PRE_RESTORE,
                    parent_id=r.operation_id,
                    restore_id=r.id,
                )
            except StackError:
                return await self._fail(restore_id, "safety_copy_failed")
            await self._patch(
                restore_id,
                current=str(op_id),
                children=[*(state.get("children") or []), str(op_id)],
            )
            return False
        if step == "volumes":
            queue = state.get("queue")
            if queue is None:
                networks: list[str] = []
                if mode == RestoreMode.FULL_STACK.value:
                    async with self.runtime.session_factory() as db:
                        copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
                        desc = plan.description(await self._bundle(db, copy))
                    networks = plan.networks_needed(desc, r.recreate_route or "agent_description")
                queue = self._volume_queue(r, networks)
                await self._patch(restore_id, queue=queue)
            if not queue:
                nxt = {"in_place": "stop", "new_volumes": "data", "full_stack": "images"}[mode]
                return await self._go(restore_id, nxt, done="volumes")
            head, rest = queue[0], queue[1:]
            type_ = m.TYPE_NETWORK_CREATE if head["what"] == "network" else m.TYPE_VOLUME_CREATE
            await self._new_child(
                restore_id, type_, r.target_node_id, head, queue=rest, queue_head=head
            )
            return False
        if step == "images":
            await self._new_child(
                restore_id,
                m.TYPE_IMAGES_CHECK,
                r.target_node_id,
                {"meta_snapshot_id": r.meta_snapshot_id, "pull": True},
            )
            return False
        if step == "stop":
            if mode == RestoreMode.IN_PLACE.value:
                await self._new_child(
                    restore_id,
                    m.TYPE_STACK_STOP,
                    r.target_node_id,
                    {
                        "stack_key": self._stack_key(r),
                        "purpose": "restore_in_place",
                        "set_restart_policy_no": True,
                        "hold_idle_timeout_s": int(m.HOLD_IDLE.total_seconds()),
                    },
                )
                return False
            reachable = bool(state.get("origin_reachable")) and r.source_node_id is not None
            if not await self._suspend_updates(restore_id) and reachable:
                # A webhook or Portainer's polling would start the old stack again.
                return await self._fail_path(restore_id, "updates_not_suspended", step_failed=True)
            if not state.get("origin_reachable") or r.source_node_id is None:
                async with self.runtime.session_factory() as db:
                    r2 = await db.get(Restore, restore_id, with_for_update=True)
                    assert r2 is not None
                    r2.origin_action = OriginAction.UNREACHABLE.value
                    await self._goto(db, r2, "data", done="stop")
                    await db.commit()
                return True
            await self._new_child(
                restore_id,
                m.TYPE_STACK_STOP,
                r.source_node_id,
                {
                    "stack_key": self._stack_key(r),
                    "purpose": "relocate",
                    "set_restart_policy_no": True,
                },
            )
            return False
        if step == "data":
            items = self._data_items(r)
            if not items:
                # A definition-only copy (owner decision of 11 Dec): nothing to write.
                nxt = {"in_place": "start", "new_volumes": "close", "full_stack": "recreate"}[mode]
                return await self._go(restore_id, nxt, done="data")
            await self._new_child(
                restore_id,
                m.TYPE_DATA,
                r.target_node_id,
                {
                    "items": items,
                    "snapshot_id": r.data_snapshot_id,
                    "stack_key": self._stack_key(r) if mode == RestoreMode.IN_PLACE.value else "",
                    # In place, the stack's own targets (confirmed by the typed name); mode 3,
                    # only the targets ticked at the start (per item); mode 2, none.
                    "overwrite_nonempty": mode == RestoreMode.IN_PLACE.value,
                },
            )
            return False
        if step == "start":
            hold_lost = bool(state.get("hold_lost"))
            if r.stop_operation_id is None and not hold_lost:
                return await self._close(restore_id)
            params: dict[str, Any] = {"stack_key": self._stack_key(r), "health_timeout_s": health}
            if hold_lost:
                params["mode"] = "check"
            else:
                params.update(
                    {
                        "mode": "held",
                        "hold_operation_id": str(r.stop_operation_id),
                        "restore_restart_policy": True,
                        "policies": (r.previous_policies or {}).get(str(r.target_node_id), []),
                        "containers": r.stopped_containers or [],
                    }
                )
            await self._new_child(restore_id, m.TYPE_STACK_START, r.target_node_id, params)
            return False
        if step == "recreate":
            if r.origin_action != OriginAction.UNREACHABLE.value and (
                not await updates.surely_suspended(self.runtime, Restore, restore_id, asyncio.sleep)
            ):
                return await self._fail_path(restore_id, "updates_not_suspended", step_failed=True)
            await self._patch(restore_id, recreate_attempted=True)
            if r.recreate_route == "portainer":
                return await self._portainer_create(restore_id)
            await self._new_child(
                restore_id,
                m.TYPE_STACK_RECREATE,
                r.target_node_id,
                {
                    "meta_snapshot_id": r.meta_snapshot_id,
                    "source": r.recreate_route,
                    "confirm_overwrite_files": r.confirm_overwrite_files,
                    "pull": True,
                    "health_timeout_s": health,
                },
            )
            return False
        if step == "switch":
            return await self._switch(restore_id)
        if step == "arrival_stop":
            if not await self._arrival_settled(restore_id, health):
                await self._patch(restore_id, portainer_error="deploy_unknown")
                await self._blocked(restore_id)
                return False
            await self._new_child(
                restore_id,
                m.TYPE_STACK_STOP,
                r.target_node_id,
                {
                    "stack_key": r.recreated_key or self._stack_key(r),
                    "purpose": "relocate",
                    "set_restart_policy_no": True,
                    "rollback": True,  # sent even when the run is cancelled (point 28)
                },
            )
            return False
        if step == "origin_start":
            assert r.source_node_id is not None
            await self._new_child(
                restore_id,
                m.TYPE_STACK_START,
                r.source_node_id,
                {
                    "stack_key": self._stack_key(r),
                    "mode": "held",
                    "health_timeout_s": health,
                    "hold_operation_id": str(r.stop_operation_id),
                    "restore_restart_policy": True,
                    "policies": (r.previous_policies or {}).get(str(r.source_node_id), []),
                    "containers": r.stopped_containers or [],
                },
            )
            return False
        if step == "close":
            return await self._close(restore_id)
        return False

    @staticmethod
    async def _run_open(db: AsyncSession, r: Restore) -> bool:
        parent = await db.get(Operation, r.operation_id) if r.operation_id else None
        return parent is not None and parent.status not in FINAL

    async def _suspend_updates(self, restore_id: UUID) -> bool:
        """Portainer's Git updates of the stack that stays on the old node
        (:mod:`ferryway_central.portainer.updates`). False: they could not be suspended."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            stack = await db.get(Stack, r.stack_id)
            assert stack is not None
            node_id, key = r.source_node_id, self._stack_key(r)
            instance, stack_id = stack.portainer_instance_id, stack.portainer_stack_id

        async def pause(seconds: float) -> None:
            await asyncio.sleep(seconds)

        return await updates.suspend(
            self.runtime,
            Restore,
            restore_id,
            node_id=node_id,
            instance=instance,
            stack_id=stack_id,
            key=key,
            pause=pause,
        )

    def _volume_queue(self, r: Restore, networks: list[str]) -> list[dict[str, Any]]:
        # Networks first (agent design R2); their settings come from the copy's definition
        # at send time.
        queue: list[dict[str, Any]] = [{"what": "network", "network": n} for n in networks]
        for it in r.items:
            if not it.get("create") or not it.get("selected", True):
                continue
            if it["kind"] in ("volume", "network_volume", "bind_to_volume"):
                queue.append(
                    {
                        "what": "volume",
                        "volume": it["target"] or it["source"],
                        "source": it["source"],
                        "kind": it["kind"],
                    }
                )
        return queue

    async def _go(self, restore_id: UUID, step: str, *, done: str | None = None) -> bool:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None
            await self._goto(db, r, step, done=done)
            await db.commit()
        return True

    # --- results of the children ------------------------------------------------------------

    async def _on_child_done(self, restore_id: UUID, child: Operation) -> None:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            step = r.step
            mode = r.mode
            state = dict(r.result or {})
        ok = child.status == OperationStatus.SUCCEEDED.value
        res = child.result or {}
        code = failure_code(res) if not ok else "none"
        restarted = bool(state.get("central_restarted"))
        cancelled = child.status == OperationStatus.CANCELLED.value
        if step == "safety_copy":
            if ok and not restarted:
                async with self.runtime.session_factory() as db:
                    copy = await db.scalar(
                        select(BackupCopy).where(BackupCopy.operation_id == child.id)
                    )
                    r2 = await db.get(Restore, restore_id, with_for_update=True)
                    assert r2 is not None
                    unsafe = copy is not None and copy.definition_only and self._data_items(r2)
                    if copy is not None:
                        copy.restore_id = restore_id
                        r2.safety_copy_id = copy.id
                    if not unsafe:
                        await self._goto(db, r2, "volumes", done="safety_copy")
                    await db.commit()
                if unsafe:
                    # Every volume and bind folder of the stack is excluded now: the safety
                    # copy holds the definition only and could not undo the write (it used to
                    # fail with nothing_to_copy). Nothing was written yet.
                    await self._fail(restore_id, "safety_copy_failed", step_failed=True)
                return
            reason = (
                "cancelled"
                if cancelled
                else ("central_restarted" if restarted and ok else "safety_copy_failed")
            )
            await self._fail(restore_id, reason, step_failed=True)
            return
        if step == "volumes":
            created = bool(res.get("created"))
            existed = bool(res.get("existed"))
            head = state.get("queue_head") or {}
            if (
                ok
                and (created or existed)
                and not (mode == RestoreMode.NEW_VOLUMES.value and existed)
            ):
                made = [*(state.get("created_objects") or [])]
                if created:
                    made.append(
                        {
                            "what": head.get("what"),
                            "name": head.get("volume") or head.get("network"),
                        }
                    )
                await self._patch(restore_id, created_objects=made, handling=None)
                if restarted:
                    await self._fail_path(restore_id, "central_restarted")
                return
            reason = {
                RestoreMode.IN_PLACE.value: "volume_conflict",
                RestoreMode.NEW_VOLUMES.value: "target_exists",
                RestoreMode.FULL_STACK.value: "arrival_prepare_failed",
            }[mode]
            if restarted:
                reason = "central_restarted"
            elif cancelled:
                reason = "cancelled"
            await self._fail(restore_id, reason, step_failed=True)
            return
        if step == "images":
            images = res.get("images") or []
            bad = any(i.get("state") == "unavailable" for i in images)
            if ok and not bad and not restarted:
                await self._go(restore_id, "stop", done="images")
                return
            if restarted:
                reason = "central_restarted"
            elif cancelled:
                reason = "cancelled"
            else:
                reason = "arrival_prepare_failed"
            await self._fail(restore_id, reason, step_failed=True)
            return
        if step == "stop":
            held = bool(res.get("held"))
            if ok or held:
                # Not ok but held: a relocate stop that failed partway under an earlier relocate
                # hold (the agent starts nothing again there); the failure path below starts
                # the origin through that hold.
                stopped = list(res.get("stopped") or [])
                policies = [
                    {
                        "container": p.get("container"),
                        "name": p.get("name"),
                        "max_retries": int(p.get("max_retries") or 0),
                    }
                    for p in res.get("previous_policies") or []
                ]
                node = r.target_node_id if mode == RestoreMode.IN_PLACE.value else r.source_node_id
                async with self.runtime.session_factory() as db:
                    r2 = await db.get(Restore, restore_id, with_for_update=True)
                    assert r2 is not None
                    if held:
                        r2.stop_operation_id = _uuid(res.get("hold_operation_id") or "") or child.id
                    r2.previous_policies = {**(r2.previous_policies or {}), str(node): policies}
                    r2.stopped_containers = stopped
                    stopped_at = res.get("stopped_at_unix_ms")
                    if stopped_at:
                        r2.first_stop_at = datetime.fromtimestamp(
                            int(stopped_at) / 1000, tz=utcnow().tzinfo
                        )
                    if mode == RestoreMode.FULL_STACK.value:
                        r2.origin_action = (
                            OriginAction.STOPPED.value
                            if stopped
                            else OriginAction.ALREADY_STOPPED.value
                        )
                    if ok:
                        await self._goto(db, r2, "data", done="stop")
                    await db.commit()
                if not ok:
                    if restarted:
                        reason = "central_restarted"
                    else:
                        reason = "cancelled" if cancelled else "origin_stop_failed"
                    await self._fail_path(restore_id, reason, step_failed=True)
                elif restarted or state.get("cancel_handled"):
                    await self._fail_path(
                        restore_id, "central_restarted" if restarted else "cancelled"
                    )
                return
            if restarted:
                reason = "central_restarted"
            elif cancelled:
                reason = "cancelled"
            else:
                in_place = mode == RestoreMode.IN_PLACE.value
                reason = "stop_failed" if in_place else "origin_stop_failed"
            if code == "closed_by_admin":
                # The stop's outcome stays unknown: the stack may be held (stopped) there.
                # "Start anyway" releases that hold; a relocate hold never expires: alerted.
                await self._patch(restore_id, stop_unknown=str(child.id))
                if mode == RestoreMode.FULL_STACK.value:
                    async with self.runtime.session_factory() as db:
                        r2 = await db.get(Restore, restore_id)
                        assert r2 is not None
                        ref = await self._ref(db, r2, child.node_id)
                    await self.runtime.restore_alerts.stack_not_restarted(
                        ref, [], "stop_outcome_unknown"
                    )
            await self._fail(restore_id, reason, step_failed=True)
            return
        if step == "data":
            await self._record_items(restore_id, res)
            if ok and not restarted and not state.get("cancel_handled"):
                if mode == RestoreMode.IN_PLACE.value:
                    await self._go(restore_id, "start", done="data")
                elif mode == RestoreMode.NEW_VOLUMES.value:
                    await self._go(restore_id, "close", done="data")
                else:
                    await self._go(restore_id, "recreate", done="data")
                return
            if restarted:
                reason = "central_restarted"
            elif cancelled or state.get("cancel_handled"):
                reason = "cancelled"
            else:
                # A check code is a refusal only while no item was begun: the same codes can
                # end a write that is already under way (a repository lost mid-write).
                started = any(it.get("write_started") for it in res.get("items") or [])
                refused = code in m.DATA_CHECK_CODES and not started
                reason = "data_refused" if refused else "data_failed"
            if not ok and mode == RestoreMode.IN_PLACE.value:
                # Decision of 11 Dec, whatever ended the write (a failure, a cancel, a central
                # restart): what it may have left partly written.
                partial = await self._partial_targets(restore_id, res)
                if partial:
                    await self._patch(restore_id, partial_write=partial)
            await self._fail_path(restore_id, reason, step_failed=True)
            return
        if step == "start":
            await self._after_start(restore_id, child, res, origin=False)
            return
        if step == "recreate":
            await self._after_recreate(restore_id, child, res)
            return
        if step == "arrival_stop":
            if ok:
                async with self.runtime.session_factory() as db:
                    r2 = await db.get(Restore, restore_id, with_for_update=True)
                    assert r2 is not None
                    if r2.stop_operation_id is not None and r2.origin_action in (
                        OriginAction.STOPPED.value,
                        OriginAction.ALREADY_STOPPED.value,
                    ):
                        await self._goto(db, r2, "origin_start")
                        await db.commit()
                        return
                    await db.commit()
                await self._fail(restore_id, state.get("first_failure") or "recreate_failed")
                return
            await self._blocked(restore_id)
            return
        if step == "origin_start":
            await self._after_start(restore_id, child, res, origin=True)
            return

    async def _partial_targets(self, restore_id: UUID, res: dict[str, Any]) -> list[str]:
        """The targets a ``restore.data`` that did not succeed may have left partly written
        (as :meth:`_written_targets` names them). Nothing when the agent never ran it: not
        accepted (``data_written``) and no result of its own (one means it ran, even when its
        "accepted" frame was lost; ``data_written`` may then be set only after this). With the
        agent's result: the items it began writing (``write_started``) or finished; none when
        it lists no item (it stopped before looking at any). Without one (no answer, a result
        lost with a restart): every target."""
        from_agent = bool(res.get("from_agent"))
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            if not r.data_written and not from_agent:
                return []
            planned = self._data_items(r)
        if not from_agent:
            return sorted({it["target"] or it["source"] for it in planned})
        # restic's exit code is set only in the write loop too (an agent before
        # ``write_started``).
        touched = {
            (it.get("kind"), it.get("source"))
            for it in res.get("items") or []
            if it.get("write_started")
            or it.get("done")
            or it.get("restic_exit_code")
            or it.get("files_restored")
            or it.get("files_deleted")
            or it.get("bytes_restored")
        }
        known = {(it["kind"], it["source"]) for it in planned}
        if touched - known:
            # An item the plan does not name (a source cut short): assume every target.
            return sorted({it["target"] or it["source"] for it in planned})
        return sorted(
            {
                it["target"] or it["source"]
                for it in planned
                if (it["kind"], it["source"]) in touched
            }
        )

    async def _record_items(self, restore_id: UUID, res: dict[str, Any]) -> None:
        items = [
            {
                k: it.get(k)
                for k in (
                    "kind",
                    "source",
                    "target",
                    "done",
                    "was_empty",
                    "total_files",
                    "files_restored",
                    "files_deleted",
                    "total_bytes",
                    "bytes_restored",
                    "failure",
                    "write_started",
                )
            }
            for it in res.get("items") or []
        ]
        await self._patch(restore_id, items=items)

    async def _after_start(
        self, restore_id: UUID, child: Operation, res: dict[str, Any], *, origin: bool
    ) -> None:
        healthy = bool(res.get("healthy")) and child.status == OperationStatus.SUCCEEDED.value
        down = [
            f"{c.get('name')}: {c.get('status') or 'unknown'}/{c.get('health') or '-'}"
            for c in res.get("containers") or []
            if not c.get("up")
        ]
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None
            node = r.source_node_id if origin else r.target_node_id
            ref = await self._ref(db, r, node)
            state = dict(r.result or {})
            healthy_at = res.get("healthy_at_unix_ms")
            if healthy and healthy_at and r.first_stop_at is not None:
                at = datetime.fromtimestamp(int(healthy_at) / 1000, tz=utcnow().tzinfo)
                r.downtime_ms = max(0, int((at - r.first_stop_at).total_seconds() * 1000))
            r.result = {**state, "health": res.get("containers") or [], "healthy": healthy}
            # Decision of 11 Dec: a write that ended partway (``partial_write``, set at the
            # data step) restarts the stack with an alert.
            first = state.get("first_failure")
            targets = [str(t) for t in state.get("partial_write") or []]
            partial = not origin and r.mode == RestoreMode.IN_PLACE.value and bool(targets)
            await db.commit()
        alerts = self.runtime.restore_alerts
        if healthy:
            await alerts.stack_restarted(ref)
            if partial:
                await alerts.restore_data_failed(ref, targets, state="running")
            if origin:
                # The origin runs again: the rollback is complete ("origin_start" is a phase
                # of the rollback step, not a step of its own).
                await self._fail(restore_id, first or "recreate_failed", done="rollback")
            elif first:
                await self._fail(restore_id, first, done="start")
            else:
                await self._go(restore_id, "close", done="start")
            return
        await alerts.stack_not_restarted(
            ref, down, "origin_not_healthy" if origin else "not_healthy"
        )
        if partial:
            # It was running: started again, but not healthy on partly restored data.
            await alerts.restore_data_failed(ref, targets, state="unhealthy")
        if origin:
            await self._patch(restore_id, origin_not_healthy=True)
            await self._fail(restore_id, first or "recreate_failed", step_failed=True)
        else:
            await self._fail(restore_id, first or "not_healthy", step_failed=True)

    async def _after_recreate(
        self, restore_id: UUID, child: Operation, res: dict[str, Any]
    ) -> None:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            state = dict(r.result or {})
        ok = child.status == OperationStatus.SUCCEEDED.value
        code = failure_code(res) if not ok else "none"
        containers = res.get("containers") or []
        is_start_check = child.type == m.TYPE_STACK_START
        if is_start_check:
            # STACK_UNKNOWN: Portainer created no container of the key on the node.
            created = code != "stack_unknown"
            healthy = ok and bool(res.get("healthy"))
            key = r.expected_key
        elif code == "central_restarted" and child.sent_at is None:
            created, healthy = False, False  # never sent: cancelled by the restart (point 32)
            key = r.expected_key
        else:
            created = bool(containers) or (not ok and code not in m.RECREATE_NOTHING_CODES)
            healthy = ok
            key = res.get("stack_key") or r.expected_key
        await self._patch(restore_id, health=containers, recreate_failure=None if ok else code)
        if not is_start_check and res.get("stack_key"):
            # The rollback's arrival stop must target the key the recreate really made.
            async with self.runtime.session_factory() as db:
                r3 = await db.get(Restore, restore_id, with_for_update=True)
                assert r3 is not None
                r3.recreated_key = str(res["stack_key"])
                await db.commit()
        if state.get("central_restarted"):
            healthy = False
        if healthy:
            async with self.runtime.session_factory() as db:
                r2 = await db.get(Restore, restore_id, with_for_update=True)
                assert r2 is not None
                r2.recreated_key = str(key)
                await self._goto(db, r2, "switch", done="recreate")
                await db.commit()
            return
        if not created:
            await self._patch(restore_id, first_failure="recreate_failed")
            await self._rollback(restore_id, step_failed=True)
            return
        if r.origin_action == OriginAction.STOPPED.value:
            await self._patch(restore_id, first_failure="not_healthy_rolled_back")
            await self._rollback(restore_id, step_failed=True)
            return
        # Point 29: nothing to roll back to; the stack now lives on the arrival node. The alert
        # comes before the step moves: an error in between repeats it, never loses it.
        async with self.runtime.session_factory() as db:
            ref = await self._ref(db, r, r.target_node_id)
        down = [
            f"{c.get('name')}: {c.get('status') or 'unknown'}/{c.get('health') or '-'}"
            for c in containers
            if not c.get("up")
        ]
        await self.runtime.restore_alerts.stack_not_restarted(ref, down, "not_healthy")
        async with self.runtime.session_factory() as db:
            r2 = await db.get(Restore, restore_id, with_for_update=True)
            assert r2 is not None
            r2.recreated_key = str(key)
            r2.result = {**(r2.result or {}), "first_failure": "not_healthy"}
            await self._goto(db, r2, "switch", done="recreate")
            await db.commit()

    async def _rollback(self, restore_id: UUID, *, step_failed: bool = False) -> None:
        """Mode 3 rollback (point 28): the arrival stop first; the origin is started only after
        it succeeded."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            if step_failed and r.step:
                await self._set_step(db, r.operation_id, r.step, StepState.FAILED)
            await self._set_step(db, r.operation_id, "rollback", StepState.RUNNING)
            r.step = "arrival_stop"
            await db.commit()

    async def _blocked(self, restore_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            ref = await self._ref(db, r, r.source_node_id)
        await self.runtime.restore_alerts.stack_not_restarted(ref, [], "rollback_blocked")
        # The new stack may run: a webhook of the old one stays suspended until "start anyway".
        await self._patch(restore_id, updates_blocked=True)
        await self._fail(restore_id, "rollback_blocked", step_failed=True)

    async def _fail_path(self, restore_id: UUID, reason: str, *, step_failed: bool = False) -> bool:
        """The failure path of the current state (safe whatever the last child did)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            state = dict(r.result or {})
            if step_failed and r.step:
                await self._set_step(db, r.operation_id, r.step, StepState.FAILED)
            # Taking a failure path handles a central restart too (it never moves forward).
            r.result = {
                **state,
                "first_failure": state.get("first_failure") or reason,
                "restart_handled": True,
            }
            if (
                r.mode == RestoreMode.IN_PLACE.value
                and r.stop_operation_id is not None
                and r.step
                in (
                    "stop",
                    "data",
                    "start",  # a restart before the start was created
                )
            ):
                await self._goto(db, r, "start")
                await db.commit()
                return True
            if r.mode == RestoreMode.FULL_STACK.value and r.switched_at is None:
                if state.get("recreate_attempted"):
                    await self._set_step(db, r.operation_id, "rollback", StepState.RUNNING)
                    r.step = "arrival_stop"
                    await db.commit()
                    return True
                if r.stop_operation_id is not None:
                    await self._set_step(db, r.operation_id, "rollback", StepState.RUNNING)
                    r.step = "origin_start"
                    await db.commit()
                    return True
            # An in-place write that ended partway on a stack that was not running (no hold,
            # so no start): the stack stays stopped on partly restored data.
            targets = [str(t) for t in state.get("partial_write") or []]
            partial = r.mode == RestoreMode.IN_PLACE.value and r.step == "data" and bool(targets)
            ref = await self._ref(db, r, r.target_node_id) if partial else None
            # The step did not move: handled only once the run has ended (below).
            r.result = {**r.result, "restart_handled": bool(state.get("restart_handled"))}
            await db.commit()
        if ref is not None:
            await self.runtime.restore_alerts.restore_data_failed(ref, targets, state="stopped")
        await self._fail(restore_id, reason)
        return False

    async def _fail(
        self, restore_id: UUID, reason: str, *, step_failed: bool = False, done: str | None = None
    ) -> bool:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            parent = await db.get(Operation, r.operation_id, with_for_update=True)
            assert parent is not None
            if step_failed and r.step:
                await self._set_step(db, parent.id, r.step, StepState.FAILED)
            if done:
                await self._set_step(db, parent.id, done, StepState.DONE)
            status = OperationStatus.CANCELLED if reason == "cancelled" else OperationStatus.FAILED
            await self._finish_db(db, r, parent, status, reason, utcnow())
            await db.commit()
        await self._after_final(restore_id)
        return False

    async def _close(self, restore_id: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            parent = await db.get(Operation, r.operation_id, with_for_update=True)
            assert parent is not None
            first = (r.result or {}).get("first_failure")
            status = OperationStatus.FAILED if first else OperationStatus.SUCCEEDED
            await self._finish_db(db, r, parent, status, first, utcnow())
            complete = not first and r.mode != RestoreMode.NEW_VOLUMES.value
            ref = await self._ref(db, r, r.target_node_id)
            # Mode 3 runs the stack on volumes it created: a partial write left behind on the
            # node it came from no longer matters. In place, only what this run wrote counts.
            restored = None if r.mode == RestoreMode.FULL_STACK.value else self._written_targets(r)
            every_item = self._writes_every_item(r)
            await db.commit()
        if complete:
            # A partial write noticed earlier is over once its targets are restored again.
            await self.runtime.restore_alerts.restore_data_complete(
                ref, restored, every_item=every_item
            )
        await self._after_final(restore_id)
        return False

    async def _finish_db(
        self,
        db: AsyncSession,
        r: Restore,
        parent: Operation,
        status: OperationStatus,
        reason: str | None,
        now: datetime,
    ) -> None:
        """Final state of the parent (caller commits): locks released, steps closed, the
        reservation of mode 3 turned into a remnant or closed, audit."""
        parent.status = status.value
        parent.finished_at = now
        parent.failure_reason = None if status == OperationStatus.SUCCEEDED else reason
        await locks.release(db, parent.id)
        for step in await db.scalars(
            select(OperationStep).where(OperationStep.operation_id == parent.id)
        ):
            if step.state == StepState.RUNNING.value:
                step.state = (
                    StepState.DONE if status == OperationStatus.SUCCEEDED else StepState.FAILED
                ).value
                step.finished_at = now
            elif step.state == StepState.PENDING.value:
                step.state = StepState.SKIPPED.value
        r.failure_reason = parent.failure_reason
        r.phase = None
        if r.mode == RestoreMode.FULL_STACK.value and r.switched_at is None:
            for claim in await db.scalars(
                select(StackKeyClaim).where(
                    StackKeyClaim.restore_id == r.id,
                    StackKeyClaim.kind == ClaimKind.RESERVED.value,
                    StackKeyClaim.closed_at.is_(None),
                )
            ):
                if (r.result or {}).get("recreate_attempted"):
                    claim.kind = ClaimKind.REMNANT.value  # stopped containers may be left there
                else:
                    claim.closed_at, claim.closed_reason = now, "rolled_back"
        await audit.record(
            db,
            action="restore.end",
            target=f"stack:{r.stack_id}",
            detail={
                "restore": str(r.id),
                "mode": r.mode,
                "state": status.value,
                "reason": parent.failure_reason,
            },
        )

    async def _after_final(self, restore_id: UUID) -> None:
        """Inventories after the end (the node pages show the new state)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            if r is None:
                return
            nodes = {r.target_node_id, r.source_node_id}
        for node_id in nodes:
            if node_id is not None and self._connected(node_id) and self.runtime.ops is not None:
                with contextlib.suppress(Exception):
                    await self.runtime.ops.request_inventory(node_id, SYSTEM)

    # --- identity switch (point 14) ---------------------------------------------------------

    async def _switch(self, restore_id: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            stack = await db.get(Stack, r.stack_id, with_for_update=True)
            assert stack is not None
            old_node, old_key = stack.node_id, stack.key
            new_key = r.recreated_key or stack.key
            stack.node_id = r.target_node_id
            stack.key = new_key
            stack.status = StackStatus.PRESENT.value
            if r.recreate_route == "portainer" and r.portainer_stack_id_created is not None:
                stack.portainer_instance_id = r.portainer_instance_id
                stack.portainer_stack_id = r.portainer_stack_id_created
            else:
                stack.portainer_instance_id = None
                stack.portainer_stack_id = None
            db.add(
                StackNodeHistory(
                    stack_id=stack.id,
                    from_node_id=old_node,
                    to_node_id=r.target_node_id,
                    at=now,
                    operation_id=r.operation_id,
                    reason="restore",
                    created_at=now,
                )
            )
            for claim in await db.scalars(
                select(StackKeyClaim).where(
                    StackKeyClaim.restore_id == r.id, StackKeyClaim.closed_at.is_(None)
                )
            ):
                claim.closed_at, claim.closed_reason = now, "switched"
            await db.flush()
            db.add(
                StackKeyClaim(
                    node_id=old_node,
                    key=old_key,
                    stack_id=stack.id,
                    kind=ClaimKind.REMNANT.value,
                    restore_id=r.id,
                    created_at=now,
                    origin_unreachable=r.origin_action == OriginAction.UNREACHABLE.value,
                )
            )
            # The stack's waiting operations still on the origin follow it.
            await db.execute(
                update(Operation)
                .where(
                    Operation.stack_id == stack.id,
                    Operation.node_id == old_node,
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.parent_id.is_(None),
                    Operation.type == "backup",
                )
                .values(node_id=r.target_node_id)
                .execution_options(synchronize_session=False)
            )
            # Components are rediscovered by the arrival node's inventory.
            await db.execute(
                update(Component)
                .where(Component.stack_id == stack.id)
                .values(present=False)
                .execution_options(synchronize_session=False)
            )
            r.switched_at = now
            await audit.record(
                db,
                action="stack.node_change",
                target=f"stack:{stack.id}",
                detail={
                    "from_node": str(old_node),
                    "to_node": str(r.target_node_id),
                    "restore": str(r.id),
                },
            )
            await self._goto(db, r, "close", done="switch")
            await db.commit()
        ops = self.runtime.ops
        if ops is not None:
            with contextlib.suppress(Exception):
                await ops.request_inventory(r.target_node_id, SYSTEM)
            # Point 14: the definition is read again on the arrival node.
            with contextlib.suppress(Exception):
                await ops.request_definition_read(r.stack_id, SYSTEM)
        if self.runtime.catalog is not None:
            # The switch is a configuration change: the catalog copy follows (stage 11).
            with contextlib.suppress(Exception):
                self.runtime.catalog.notify_config_change()
        return True

    # --- Portainer route (points 25 and 26) -------------------------------------------------

    async def _portainer_access(
        self, db: AsyncSession, r: Restore
    ) -> tuple[Any, int, dict[str, Any] | None] | None:
        """(instance access, arrival endpoint, Portainer body) of the plan, None when the route
        cannot be used. The body holds the file and environment values: memory only."""
        from ferryway_central.db.models import PortainerInstance
        from ferryway_central.portainer.sync import access_of

        node = await db.get(Node, r.target_node_id)
        stack = await db.get(Stack, r.stack_id)
        copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
        keys = self.runtime.keys
        if node is None or node.portainer_instance_id is None or node.portainer_endpoint_id is None:
            return None
        inst = await db.get(PortainerInstance, node.portainer_instance_id)
        if inst is None or keys is None or self.runtime.portainer is None:
            return None
        possible, _reason, body = plan.portainer_route(
            await self._bundle(db, copy), stack.kind if stack else "compose"
        )
        if not possible or body is None:
            return None
        return access_of(inst, keys.db_secrets), int(node.portainer_endpoint_id), body

    async def _ask_portainer(self, restore_id: UUID) -> "_PortainerNames | None":
        """The stacks of the arrival node's Portainer with the name of this plan, None when the
        checks do not need them. No transaction is open while Portainer is called: it may take
        its whole time limit, and on SQLite every other writer would wait for it."""
        from ferryway_central.portainer.client import PortainerError

        async with read_session(self.runtime.session_factory) as db:
            r = await db.get(Restore, restore_id)
            if r is None or r.state != RestoreState.CHECKING.value or not _asks_portainer(r):
                return None
            preflight = r.preflight or {}
            if not preflight.get("started"):
                return None
            for op_text in preflight.get("children", {}).values():
                op = await db.get(Operation, UUID(op_text))
                if op is not None and op.status not in FINAL:
                    return None  # evaluated after its result
            gen = preflight.get("gen")
            found = await self._portainer_access(db, r)
        if found is None:
            return _PortainerNames(gen, "not_expressible")
        access, endpoint, body = found
        assert body is not None and self.runtime.portainer is not None
        name = str(body["name"])
        del body, found
        try:
            async with self.runtime.portainer.client(access) as client:
                here = any(s.name == name for s in await client.stacks(endpoint))
                elsewhere = any(
                    s.name == name and s.endpoint_id != endpoint for s in await client.stacks_all()
                )
        except PortainerError:
            return _PortainerNames(gen, "unreachable")
        return _PortainerNames(gen, "here" if here else "elsewhere" if elsewhere else "free", name)

    @staticmethod
    def _portainer_preflight(names: "_PortainerNames", add: Callable[..., None]) -> None:
        """Section "Portainer route": a stack name taken on the arrival environment is red;
        taken on another environment of the instance, yellow (Portainer may refuse it: the
        agent route is then used); an instance that does not answer, yellow (the creation
        waits)."""
        if names.answer == "not_expressible":
            add(
                "recreate",
                "yellow",
                "restore.checks.route_fallback",
                reason="portainer_not_expressible",
            )
        elif names.answer == "unreachable":
            add("recreate", "yellow", "restore.checks.portainer_unreachable")
        elif names.answer == "here":
            add("recreate", "red", "restore.checks.portainer_name_taken", name=names.name)
        elif names.answer == "elsewhere":
            add("recreate", "yellow", "restore.checks.portainer_name_elsewhere", name=names.name)
        else:
            add("recreate", "green", "restore.checks.route_portainer")

    async def _portainer_create(self, restore_id: UUID) -> bool:
        """Create the stack through the arrival node's Portainer instance, then check its
        health with ``stack.start`` CHECK. A lost answer is never retried blindly."""
        from ferryway_central.portainer.client import NO_ANSWER, PortainerError

        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            stack = await db.get(Stack, r.stack_id)
            found = await self._portainer_access(db, r)
            node = await db.get(Node, r.target_node_id)
            inst_id = node.portainer_instance_id if node else None
            attempted = bool((r.result or {}).get("portainer_create_sent"))
            sent_at = self._create_sent_at(r)
        sync = self.runtime.portainer
        if found is None or sync is None or inst_id is None:
            return await self._to_agent_route(restore_id, "portainer_not_expressible")
        access, endpoint, body = found
        assert body is not None
        body_name = str(body["name"])
        try:
            async with sync.client(access) as client:
                # A stack with this name on the arrival environment is this restore's own only
                # when an earlier create of this run may have reached Portainer (its answer
                # lost); otherwise it is someone else's: the name is refused.
                existing = [s for s in await client.stacks(endpoint) if s.name == body["name"]]
                if existing and not attempted:
                    return await self._to_agent_route(restore_id, "portainer_refused")
                if existing:
                    created_id = existing[0].id
                else:
                    if not await self._mark_create_sent(restore_id):
                        await self._patch(restore_id, cancel_handled=True)
                        return await self._fail_path(restore_id, "cancelled")
                    created_id = await client.create_standalone_string_stack(
                        endpoint, body["name"], body["file"], body["env"]
                    )
        except PortainerError as err:
            del body
            if err.code == "conflict" and attempted:
                # The name may be taken by this run's own earlier create (its answer lost,
                # the stack not listed yet): never cleared before that create is settled.
                return await self._conflict_after_lost_create(
                    restore_id, access, endpoint, body_name, sent_at, stack
                )
            if err.code == "conflict":
                # The name is taken and no create of this run went out: Portainer created
                # nothing for this run.
                await self._patch(restore_id, portainer_create_sent=False)
                return await self._to_agent_route(restore_id, "portainer_refused")
            if err.code in NO_ANSWER:
                return await self._wait_portainer(restore_id)
            await self._patch(restore_id, first_failure="recreate_failed", portainer_error=err.code)
            await self._rollback(restore_id, step_failed=True)
            return True
        del body
        async with self.runtime.session_factory() as db:
            r2 = await db.get(Restore, restore_id, with_for_update=True)
            assert r2 is not None
            r2.portainer_stack_id_created = int(created_id)
            r2.portainer_instance_id = inst_id
            await db.commit()
        health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
        settled = await self._portainer_settle(
            access, endpoint, body_name, int(created_id), m.portainer_deploy_wait(health)
        )
        return await self._after_settle(restore_id, r, settled, health)

    async def _after_settle(self, restore_id: UUID, r: Restore, settled: str, health: int) -> bool:
        if settled == "unknown":
            # Still deploying, or not answering: Portainer may yet start the stack on the
            # arrival node, so the origin is not started again (the admin decides).
            await self._patch(
                restore_id, first_failure="recreate_failed", portainer_error="deploy_unknown"
            )
            await self._blocked(restore_id)
            return False
        if settled != "deployed":
            await self._patch(restore_id, first_failure="recreate_failed", portainer_error="deploy")
            await self._rollback(restore_id, step_failed=True)
            return True
        await self._new_child(
            restore_id,
            m.TYPE_STACK_START,
            r.target_node_id,
            {"stack_key": r.expected_key, "mode": "check", "health_timeout_s": health},
        )
        return False

    async def _conflict_after_lost_create(
        self,
        restore_id: UUID,
        access: Any,
        endpoint: int,
        name: str,
        sent_at: datetime | None,
        stack: Stack | None,
    ) -> bool:
        """A create refused (name taken) after an earlier create of this run whose answer was
        lost. The stack holding the name is this run's own while it may be: the run waits for
        it by name, then adopts it (the next pass finds it on the arrival environment), or
        takes the agent route once Portainer surely has no such stack there."""
        health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
        settled = await self._portainer_settle(
            access, endpoint, name, None, m.portainer_deploy_wait(health), sent_at=sent_at
        )
        if settled == "absent":
            # Not on the arrival environment: the name is taken elsewhere; nothing of this
            # run can deploy any more.
            await self._patch(restore_id, portainer_create_sent=False)
            return await self._to_agent_route(restore_id, "portainer_refused")
        if settled == "unknown":
            # Still deploying, or not answering: as for a create whose deployment does not end.
            await self._patch(
                restore_id, first_failure="recreate_failed", portainer_error="deploy_unknown"
            )
            await self._blocked(restore_id)
            return False
        return True  # listed now: the next pass adopts it (``existing``)

    @staticmethod
    def _create_sent_at(r: Restore) -> datetime | None:
        text = (r.result or {}).get("portainer_create_sent_at")
        try:
            return datetime.fromisoformat(text) if isinstance(text, str) else None
        except ValueError:
            return None

    async def _mark_create_sent(self, restore_id: UUID) -> bool:
        """Record that the create goes to Portainer, unless a cancel came first (False): from
        here on the run is no longer cancellable (``cancel``)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            parent = await db.get(Operation, r.operation_id)
            if parent is not None and parent.cancel_requested_at is not None:
                await db.rollback()
                return False
            # The time of the latest create: a lookup by name trusts "no such stack" only once
            # Portainer had the time to store it (``_portainer_settle``), also after a restart.
            r.result = {
                **(r.result or {}),
                "portainer_create_sent": True,
                "portainer_create_sent_at": utcnow().isoformat(),
            }
            await db.commit()
        return True

    async def _portainer_settle(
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
        """Wait while Portainer still deploys a stack this run created
        (:func:`ferryway_central.portainer.settle.settle_stack`, shared with the migration)."""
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

    async def _arrival_settled(self, restore_id: UUID, health: int) -> bool:
        """Before the rollback's arrival stop on the Portainer route: a stack Portainer may
        still be deploying would start after the stop found nothing, and then run on both
        nodes once the origin is started again. False (unknown) blocks the rollback."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            if not (r.result or {}).get("portainer_create_sent"):
                return True
            found = await self._portainer_access(db, r)
            stack_id = r.portainer_stack_id_created
            sent_at = self._create_sent_at(r)
        if found is None:
            return False
        access, endpoint, body = found
        assert body is not None
        name = str(body["name"])
        del body
        settled = await self._portainer_settle(
            access, endpoint, name, stack_id, m.portainer_deploy_wait(health), sent_at=sent_at
        )
        return settled != "unknown"

    async def _to_agent_route(self, restore_id: UUID, reason: str) -> bool:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None
            r.recreate_route, r.route_reason = "agent_description", reason
            r.phase = None
            await db.commit()
        return True

    async def _wait_portainer(self, restore_id: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            if r.phase != "waiting_portainer":
                r.phase = "waiting_portainer"
                r.phase_until = now + m.PORTAINER_WAIT
            r.result = {**(r.result or {}), "portainer_next": (now + m.PORTAINER_RETRY).isoformat()}
            await locks.release(db, r.operation_id)
            await db.commit()
        return False

    async def _portainer_wait(self, restore_id: UUID, *, now_try: bool = False) -> bool:
        """``waiting_portainer``: retry every 2 minutes, locks taken again first; after 24 h the
        rollback (``portainer_unavailable``)."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            assert r is not None and r.operation_id is not None
            nxt = (r.result or {}).get("portainer_next")
            expired = r.phase_until is not None and now >= r.phase_until
            cancelled = bool((r.result or {}).get("portainer_cancel"))
            if (
                not now_try
                and not expired
                and not cancelled
                and nxt
                and datetime.fromisoformat(nxt) > now
            ):
                return False
            wanted = [(LockResource.NODE, r.target_node_id, LockMode.EXCLUSIVE)]
            if (r.result or {}).get("origin_reachable") and r.source_node_id:
                wanted.append((LockResource.NODE, r.source_node_id, LockMode.EXCLUSIVE))
            if r.repository_id:
                wanted.append((LockResource.REPOSITORY, r.repository_id, LockMode.SHARED))
            if not await locks.try_acquire(db, r.operation_id, wanted):
                await db.rollback()
                return False  # the next sweep tries again
            r.phase = None
            if cancelled or expired:
                # The rollback as for "created nothing", with every lock of the run.
                reason = "cancelled" if cancelled else "portainer_unavailable"
                r.result = {
                    **(r.result or {}),
                    "first_failure": (r.result or {}).get("first_failure") or reason,
                    "cancel_handled": True,
                }
                await self._set_step(db, r.operation_id, "recreate", StepState.FAILED)
                await self._set_step(db, r.operation_id, "rollback", StepState.RUNNING)
                r.step = "arrival_stop"
            await db.commit()
        return True

    async def portainer_retry(self, restore_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is not None and r.phase != "waiting_portainer" and await updates.retry_now(db, r):
                await db.commit()
                self.spawn(updates.put_back(self.runtime, Restore, restore_id))
                return
            if r is None or r.phase != "waiting_portainer":
                raise RestoreRefusedError(
                    "the restore is not waiting for Portainer", code="not_waiting"
                )
            r.result = {**(r.result or {}), "portainer_next": utcnow().isoformat()}
            await db.commit()
        self.spawn(self.advance(restore_id))

    async def switch_to_agent(self, restore_id: UUID) -> None:
        """ "Recreate with Ferryway instead": the agent's description route."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None or r.phase != "waiting_portainer":
                raise RestoreRefusedError(
                    "the restore is not waiting for Portainer", code="not_waiting"
                )
            if (r.result or {}).get("portainer_create_sent"):
                # The create may have reached Portainer (its answer was lost): Portainer could
                # still deploy the stack while the agent recreates it on the same node. Only
                # a retry (it looks the stack up by name) or a cancel (the rollback settles
                # first) is safe.
                raise RestoreRefusedError(
                    "Portainer may already have the stack", code="portainer_create_sent"
                )
            r.recreate_route, r.route_reason = "agent_description", "chosen"
            r.result = {**(r.result or {}), "portainer_next": utcnow().isoformat()}
            await db.commit()
        self.spawn(self.advance(restore_id))

    # --- frames from the agent: the restore's hooks ------------------------------------------

    async def build_frame(self, db: AsyncSession, op: Operation) -> pb.Operation | None:
        """The frame of a child, from its safe parameters and (in memory) the copy's
        definition and the repository password."""
        keys = self.runtime.keys
        params = op.params or {}
        r = await db.get(Restore, op.restore_id) if op.restore_id else None
        if keys is None:
            return None
        if r is None:
            # A remnant stop (point 31) outlives its restore (purged after 180 days).
            if op.type == m.TYPE_STACK_STOP and params.get("remnant_claim"):
                frame = pb.Operation(operation_id=str(op.id), type=op.type)
                frame.stack_stop.CopyFrom(
                    pb.StackStopParams(
                        stack_key=str(params.get("stack_key")),
                        stack_id=str(op.stack_id),
                        purpose=pb.STACK_HOLD_PURPOSE_RELOCATE,
                        set_restart_policy_no=True,
                        keep_stopped=True,
                    )
                )
                return frame
            return None
        frame = pb.Operation(operation_id=str(op.id), type=op.type)
        repo = None
        if op.type in m.READING_TYPES:
            repo = await db.get(Repository, r.repository_id) if r.repository_id else None
            if repo is None:
                return None

        def repository() -> pb.RestoreRepository:
            assert repo is not None
            return pb.RestoreRepository(url=url, password=keys.repository_password(repo.id))

        url = await self._repository_url(db, repo) if repo is not None else ""
        kinds = {
            "volume": pb.RESTORE_ITEM_KIND_VOLUME,
            "bind": pb.RESTORE_ITEM_KIND_BIND,
            "bind_to_volume": pb.RESTORE_ITEM_KIND_BIND_TO_VOLUME,
        }
        if op.type in (m.TYPE_DATA, m.TYPE_DATA_CHECK):
            p = pb.RestoreDataParams(
                repository=repository(),
                snapshot_id=str(params.get("snapshot_id") or r.data_snapshot_id),
                stack_key=str(params.get("stack_key") or ""),
                items=[
                    pb.RestoreDataItem(
                        kind=kinds[i["kind"]],
                        source=i["source"],
                        target=i.get("target") or "",
                        overwrite_nonempty=bool(i.get("overwrite_nonempty")),
                    )
                    for i in params.get("items") or []
                ],
                overwrite_nonempty=bool(params.get("overwrite_nonempty")),
            )
            if op.type == m.TYPE_DATA:
                frame.restore_data.CopyFrom(p)
            else:
                frame.restore_data_check.CopyFrom(p)
        elif op.type == m.TYPE_IMAGES_CHECK:
            frame.restore_images_check.CopyFrom(
                pb.RestoreImagesCheckParams(
                    repository=repository(),
                    meta_snapshot_id=str(r.meta_snapshot_id or ""),
                    pull=bool(params.get("pull")),
                )
            )
        elif op.type in (m.TYPE_STACK_RECREATE, m.TYPE_STACK_CHECK):
            source = (
                pb.RESTORE_DEFINITION_SOURCE_COMPOSE_FILES
                if params.get("source") == "agent_compose"
                else pb.RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION
            )
            p2 = pb.RestoreStackRecreateParams(
                repository=repository(),
                meta_snapshot_id=str(r.meta_snapshot_id or ""),
                source=source,
                confirm_overwrite_files=bool(params.get("confirm_overwrite_files")),
                pull=bool(params.get("pull")),
                health_timeout_s=int(params.get("health_timeout_s") or 0),
            )
            if op.type == m.TYPE_STACK_RECREATE:
                frame.restore_stack_recreate.CopyFrom(p2)
            else:
                frame.restore_stack_check.CopyFrom(p2)
        elif op.type == m.TYPE_VOLUME_CREATE:
            copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
            desc = plan.description(await self._bundle(db, copy))
            name = str(params.get("volume"))
            spec = plan.volume_spec(desc, str(params.get("source") or name)) or {
                "driver": "",
                "driver_opts": {},
                "labels": {},
            }
            if r.mode == RestoreMode.NEW_VOLUMES.value:
                # Local only, no Compose labels: no project adopts a restored volume.
                spec = {
                    "driver": "",
                    "driver_opts": {} if spec["driver"] else spec["driver_opts"],
                    "labels": {plan.RESTORED_FROM: str(r.copy_id), plan.RESTORE_LABEL: str(r.id)},
                }
                if any(k in spec["driver_opts"] for k in ("type", "o", "device")):
                    spec["driver_opts"] = {}
            frame.restore_volume_create.CopyFrom(
                pb.RestoreVolumeCreateParams(
                    name=name,
                    driver=spec["driver"],
                    driver_opts=spec["driver_opts"],
                    labels=spec["labels"],
                )
            )
        elif op.type == m.TYPE_NETWORK_CREATE:
            copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
            desc = plan.description(await self._bundle(db, copy))
            ns = plan.network_spec(desc, str(params.get("network")))
            frame.restore_network_create.CopyFrom(
                pb.RestoreNetworkCreateParams(
                    name=ns["name"],
                    driver=ns["driver"],
                    options=ns["options"],
                    labels=ns["labels"],
                    internal=ns["internal"],
                    attachable=ns["attachable"],
                    enable_ipv6=ns["enable_ipv6"],
                    ipam_driver=ns["ipam_driver"],
                    ipam=[
                        pb.IpamPool(
                            subnet=p["subnet"], gateway=p["gateway"], ip_range=p["ip_range"]
                        )
                        for p in ns["ipam"]
                    ],
                )
            )
        elif op.type == m.TYPE_STACK_STOP:
            frame.stack_stop.CopyFrom(
                pb.StackStopParams(
                    stack_key=str(params.get("stack_key")),
                    stack_id=str(r.stack_id),
                    purpose=pb.STACK_HOLD_PURPOSE_RELOCATE
                    if params.get("purpose") == "relocate"
                    else pb.STACK_HOLD_PURPOSE_RESTORE_IN_PLACE,
                    set_restart_policy_no=bool(params.get("set_restart_policy_no")),
                    hold_idle_timeout_s=int(params.get("hold_idle_timeout_s") or 0),
                    # The stack lives on another node: whatever fails, never started here.
                    keep_stopped=bool(params.get("remnant_claim")),
                )
            )
        elif op.type == m.TYPE_STACK_START:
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

    def child_final(self, op_id: UUID, parent_id: UUID | None, restore_id: UUID | None) -> None:
        if parent_id is None:
            self.spawn(self._after_remnant_stop(op_id))  # its restore may be purged
        if restore_id is None:
            return
        if parent_id is None:
            self.spawn(self.evaluate(restore_id))
            self.spawn(self._after_start_anyway(op_id))
        else:
            self.spawn(self.advance(restore_id))

    async def _after_start_anyway(self, op_id: UUID) -> None:
        """The outcome of "start anyway" closes or keeps the ``stack_not_restarted`` alert."""
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)
            if op is None or op.type != m.TYPE_STACK_START or op.restore_id is None:
                return
            if op.failure_reason == "central_restarted" and op.sent_at is None:
                return  # never sent (stage 11 recovery hold): nothing was started
            r = await db.get(Restore, op.restore_id)
            if r is None:
                return
            ref = await self._ref(db, r, op.node_id)
            res = op.result or {}
            healthy = op.status == OperationStatus.SUCCEEDED.value and bool(res.get("healthy"))
            never_ran = op.sent_at is None
        alerts = self.runtime.restore_alerts
        if healthy:
            await self._patch(r.id, updates_blocked=False)
            await alerts.stack_restarted(ref)
            return
        down = [
            f"{c.get('name')}: {c.get('status') or 'unknown'}/{c.get('health') or '-'}"
            for c in res.get("containers") or []
            if not c.get("up")
        ]
        if never_ran:  # the node stayed busy or away until the limit
            await alerts.stack_not_restarted(ref, down, "start_anyway_not_run")
            return
        await alerts.stack_not_restarted(ref, down, "start_anyway_not_healthy")

    async def _after_remnant_stop(self, op_id: UUID) -> None:
        """The outcome of a remnant's stop (:meth:`stop_remnant`): anything but a success, an
        outcome unknown for an hour included, raises the critical "may be running on two nodes";
        a success closes it. No alert when the claim was closed meanwhile (the alert worker
        closes an open one), nor for a withdrawn stop. Should this be lost (a database error, a
        crash), the alert worker opens the alert from the claim and its last stop."""
        async with read_session(self.runtime.session_factory) as db:
            op = await db.get(Operation, op_id)  # called for every child without a parent
            if (
                op is None
                or op.type != m.TYPE_STACK_STOP
                or not (op.params or {}).get("remnant_claim")
            ):
                return
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            claim_id = _uuid(str((op.params or {}).get("remnant_claim") or "")) if op else None
            if op is None or op.type != m.TYPE_STACK_STOP or claim_id is None:
                return
            claim = await db.get(StackKeyClaim, claim_id, with_for_update=True)
            if claim is None or claim.closed_at is not None or remnants.withdrawn(op):
                return
            stopped = op.status == OperationStatus.SUCCEEDED.value
            if stopped:
                claim.stopped_at = op.finished_at
            ref = await self._claim_ref(db, claim, op_id)
            await db.commit()
        if stopped:
            await self.runtime.restore_alerts.stack_stopped_on_left_node(ref)
        else:
            await self.runtime.restore_alerts.stack_running_on_two_nodes(ref)

    @staticmethod
    async def _claim_ref(
        db: AsyncSession, claim: StackKeyClaim, operation_id: UUID | None = None
    ) -> StackRef:
        stack = await db.get(Stack, claim.stack_id)
        node = await db.get(Node, claim.node_id)
        return StackRef(
            stack_id=claim.stack_id,
            stack_name=stack.name if stack else None,
            node_id=claim.node_id,
            node_name=node.name if node else None,
            restore_id=claim.restore_id,
            operation_id=operation_id,
        )

    async def child_accepted(self, op_id: UUID) -> None:
        """``restore.data`` accepted: from now on the volumes may be partly written."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if (
                op is None
                or op.type != m.TYPE_DATA
                or op.parent_id is None
                or op.restore_id is None
            ):
                return
            r = await db.get(Restore, op.restore_id, with_for_update=True)
            if r is not None and not r.data_written:
                r.data_written = True
                await db.commit()

    async def on_hold_state(self, node_id: UUID, state: pb.StackHoldState) -> None:
        """A hold released by the agent itself before the restore's start (mode 1): the start
        becomes a CHECK and the restore ends ``hold_lost``; a relocate hold found running:
        point 31."""
        hold_id = _uuid(state.hold_operation_id)
        if hold_id is None:
            return
        async with self.runtime.session_factory() as db:
            r = await db.scalar(
                select(Restore).where(Restore.stop_operation_id == hold_id).with_for_update()
            )
            if r is None:
                return
            if (
                state.state == "released"
                and state.released_by in ("idle_timeout", "agent_start", "pruned")
                and r.mode == RestoreMode.IN_PLACE.value
                and not (r.result or {}).get("hold_lost")
            ):
                parent = await db.get(Operation, r.operation_id) if r.operation_id else None
                if parent is not None and parent.status not in FINAL:
                    r.result = {
                        **(r.result or {}),
                        "hold_lost": True,
                        "first_failure": (r.result or {}).get("first_failure") or "hold_lost",
                    }
                    await db.commit()

    # --- cancel, recovery, sweep ------------------------------------------------------------

    async def cancel(self, restore_id: UUID) -> str:
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None:
                raise RestoreRefusedError("restore not found", code="not_found", status=404)
            if r.state in (
                RestoreState.DRAFT.value,
                RestoreState.CHECKING.value,
                RestoreState.READY.value,
            ):
                r.state = RestoreState.DISCARDED.value
                children = list(
                    await db.scalars(
                        select(Operation.id).where(
                            Operation.restore_id == restore_id, Operation.status.in_(ACTIVE)
                        )
                    )
                )
                await db.commit()
                for op_id in children:
                    await self.cancel_child(op_id)
                return RestoreState.DISCARDED.value
            if r.state == RestoreState.DISCARDED.value or r.operation_id is None:
                raise RestoreRefusedError("the restore has already ended", code="finished")
            parent = await db.get(Operation, r.operation_id, with_for_update=True)
            if parent is None or parent.status in FINAL:
                raise RestoreRefusedError("the restore has already ended", code="finished")
            if (
                r.switched_at is not None
                or r.step in ("start", "origin_start", "close")
                or (
                    (r.result or {}).get("portainer_create_sent") and r.phase != "waiting_portainer"
                )
            ):
                # Once Portainer has the create, the stack moves or the rollback decides.
                raise RestoreRefusedError(
                    "the restore can no longer be cancelled", code="not_cancellable"
                )
            parent.cancel_requested_at = parent.cancel_requested_at or utcnow()
            if parent.status == OperationStatus.PENDING.value:
                await self._finish_db(
                    db, r, parent, OperationStatus.CANCELLED, "cancelled", utcnow()
                )
                await db.commit()
                return OperationStatus.CANCELLED.value
            if r.phase == "waiting_portainer":
                # The run stays paused until it holds every lock again (target, origin,
                # repository); then the rollback as for "created nothing" (design, Cancel).
                r.result = {**(r.result or {}), "portainer_cancel": True}
            status: str = parent.status
            await db.commit()
        self.spawn(self.advance(restore_id))
        return status

    async def recover(self) -> None:
        """At startup (point 32): children left sent or running become unknown; a running
        parent is marked: it waits for its current child, then takes the failure path of that
        step and never moves forward."""
        await self.recover_children()
        now = utcnow()
        async with self.runtime.session_factory() as db:
            for r in await db.scalars(
                select(Restore)
                .join(Operation, Operation.id == Restore.operation_id)
                .where(Operation.status == OperationStatus.RUNNING.value)
            ):
                r.result = {**(r.result or {}), "central_restarted": True}
                if r.step not in _FORWARD_STEPS:
                    continue  # a start or a rollback step: its pending child still goes out
                # A child of a step that moves forward and was never sent is not sent now.
                for op in await db.scalars(
                    select(Operation)
                    .where(
                        Operation.parent_id == r.operation_id,
                        self._scope(),
                        Operation.status == OperationStatus.PENDING.value,
                    )
                    .with_for_update()
                ):
                    op.result = {"outcome": "failed", "failure": "central_restarted"}
                    await self.finalize_child(
                        db, op, OperationStatus.FAILED, "central_restarted", now
                    )
            await db.commit()

    # --- recovery hold (stage 11, Resolved 22) -------------------------------------------------

    async def close_inherited(self) -> int:
        """While the central is held after a restore from the catalog: every restore that was
        open in the catalog ends ``failed`` ``recovery_hold`` with no forward or rollback step
        on the nodes (the old central asked for it and may be running it still; this one never
        acts on it; its stack may be left stopped, so "start anyway" is offered), and the
        standalone children queued in the catalog (a remnant stop, "start anyway", a plan's
        checks) are never sent. Called right after the restore and at every start; the guards
        in ``_advance_once`` and ``_child_problem`` cover what a sweep reaches first. Returns
        the number of restores closed."""
        pending = OperationStatus.PENDING.value
        async with self.runtime.session_factory() as db:
            limit = await self.runtime.recovery_hold.cutoff(db)
            if limit is None:
                return 0
            ids = list(
                await db.scalars(
                    select(Restore.id)
                    .join(Operation, Operation.id == Restore.operation_id)
                    .where(
                        Operation.status.in_((pending, OperationStatus.RUNNING.value)),
                        Operation.created_at < limit,
                    )
                )
            )
            now = utcnow()
            for op in await db.scalars(
                select(Operation)
                .where(
                    self._scope(),
                    Operation.parent_id.is_(None),
                    Operation.status == pending,
                    Operation.created_at < limit,
                )
                .with_for_update()
            ):
                op.result = {"outcome": "failed", "failure": "central_restarted"}
                await self.finalize_child(db, op, OperationStatus.FAILED, "central_restarted", now)
            await db.commit()
        closed = 0
        for rid in ids:
            if await self._close_inherited(rid):
                closed += 1
        return closed

    async def _close_inherited(self, restore_id: UUID) -> bool:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id, with_for_update=True)
            if r is None or r.operation_id is None:
                return False
            parent = await db.get(Operation, r.operation_id, with_for_update=True)
            if parent is None or parent.status in FINAL:
                return False
            if not await hold.inherited(self.runtime.recovery_hold, db, parent.created_at):
                return False
            r.result = {
                **(r.result or {}),
                "central_restarted": True,
                "restart_handled": True,
                "first_failure": (r.result or {}).get("first_failure") or hold.REASON,
                "updates_blocked": bool((r.result or {}).get("recreate_attempted")),
            }
            for child in await db.scalars(
                select(Operation)
                .where(
                    Operation.parent_id == parent.id,
                    self._scope(),
                    Operation.status == OperationStatus.PENDING.value,
                )
                .with_for_update()
            ):
                child.result = {"outcome": "failed", "failure": "central_restarted"}
                await self.finalize_child(
                    db, child, OperationStatus.FAILED, "central_restarted", now
                )
            # Decision of 11 Dec (partial write): an in-place write the node had accepted may
            # still run for the old central or have ended partway, and no start follows here;
            # this central cannot tell, so every target counts as possibly partly written.
            targets: list[str] = []
            ref: StackRef | None = None
            if r.mode == RestoreMode.IN_PLACE.value and r.step == "data" and r.data_written:
                targets = sorted({it["target"] or it["source"] for it in self._data_items(r)})
                if targets:
                    r.result = {**(r.result or {}), "partial_write": targets}
                    ref = await self._ref(db, r, r.target_node_id)
            # A child the old central had sent stays as it is (unknown after a restart): its
            # node reports it, and the closed parent takes no step from it.
            await self._finish_db(db, r, parent, OperationStatus.FAILED, hold.REASON, now)
            await db.commit()
        if ref is not None:
            await self.runtime.restore_alerts.restore_data_failed(ref, targets, state="stopped")
        log.warning(
            "restore %s was open in the restored catalog: closed as failed, nothing sent to "
            "the nodes (recovery hold)",
            restore_id,
        )
        return True

    async def purge(self, now: datetime) -> int:
        """Restores whose parent ended, and plans never started, older than 180 days (like the
        operations), with their children, steps and logs; claims and node history stay."""
        from sqlalchemy import delete

        from ferryway_central.db.models_operations import OperationLog

        cutoff = now - timedelta(days=180)
        async with self.runtime.session_factory() as db:
            old = list(
                await db.scalars(
                    select(Restore.id)
                    .outerjoin(Operation, Operation.id == Restore.operation_id)
                    .where(
                        Restore.created_at < cutoff,
                        (
                            Operation.id.is_(None)
                            & Restore.state.in_(("discarded", "draft", "ready"))
                        )
                        | (Operation.status.in_(FINAL) & (Operation.finished_at < cutoff)),
                    )
                )
            )
            if not old:
                return 0
            ops = list(
                await db.scalars(
                    select(Operation.id).where(
                        Operation.restore_id.in_(old), Operation.status.in_(FINAL)
                    )
                )
            )
            if ops:
                await db.execute(delete(OperationLog).where(OperationLog.operation_id.in_(ops)))
                await db.execute(delete(OperationStep).where(OperationStep.operation_id.in_(ops)))
                await db.execute(
                    update(BackupCopy)
                    .where(BackupCopy.operation_id.in_(ops))
                    .values(operation_id=None)
                )
            # Claims stay (their remnant stop no longer needs the restore row).
            await db.execute(
                update(StackKeyClaim)
                .where(StackKeyClaim.restore_id.in_(old))
                .values(restore_id=None)
                .execution_options(synchronize_session=False)
            )
            await db.execute(delete(Restore).where(Restore.id.in_(old)))
            if ops:
                await db.execute(delete(Operation).where(Operation.id.in_(ops)))
            await audit.record(
                db, action="maintenance.purge_restores", detail={"restores": len(old)}
            )
            await db.commit()
        return len(old)

    async def sweep(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        if self._last_purge is None or now - self._last_purge >= timedelta(hours=1):
            self._last_purge = now
            await self.purge(now)
        for rid in await updates.due(self.runtime, Restore, self._run_open, now):
            self.spawn(updates.put_back(self.runtime, Restore, rid))
        alerts = await self.sweep_children(now)
        for op, since in alerts:
            await self._after_remnant_stop(op.id)
            async with self.runtime.session_factory() as db:
                r = await db.get(Restore, op.restore_id) if op.restore_id else None
                if r is None:
                    continue
                ref = await self._ref(db, r, op.node_id)
            await self.runtime.restore_alerts.operation_unknown(
                StackRef(**{**ref.__dict__, "operation_id": op.id}), since
            )
        expired = (
            Restore.state.in_(
                (
                    RestoreState.DRAFT.value,
                    RestoreState.READY.value,
                    RestoreState.CHECKING.value,
                )
            ),
            Restore.expires_at <= now,
        )
        async with read_session(self.runtime.session_factory) as db:
            open_ids = list(
                await db.scalars(
                    select(Restore.id)
                    .join(Operation, Operation.id == Restore.operation_id)
                    .where(
                        Operation.status.in_(
                            (OperationStatus.PENDING.value, OperationStatus.RUNNING.value)
                        )
                    )
                )
            )
            checking = list(
                await db.scalars(
                    select(Restore.id).where(Restore.state == RestoreState.CHECKING.value)
                )
            )
            late = await db.scalar(select(Restore.id).where(*expired).limit(1))
        if late is not None:  # drafts expire after 24 h
            async with self.runtime.session_factory() as db:
                await db.execute(
                    update(Restore)
                    .where(*expired)
                    .values(state=RestoreState.DISCARDED.value)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
        # Each run in its own task: one that waits (an inventory, Portainer) never holds up
        # the others or the next sweep; ``advance`` skips a run that is already moving.
        for rid in open_ids:
            self.spawn(self.advance(rid))
        for rid in checking:
            self.spawn(self.evaluate(rid))

    # --- actions after an end ---------------------------------------------------------------

    # Ends after which the stack may be left stopped by the run (start-anyway applies).
    _START_ANYWAY = frozenset(
        (
            "rollback_blocked",
            "hold_lost",
            "not_healthy",
            "data_failed",
            "data_refused",
            hold.REASON,  # stage 11: an inherited restore closed with no step on the nodes
        )
    )

    async def start_anyway(
        self, restore_id: UUID, *, confirm: Callable[[AsyncSession], Awaitable[None]] | None = None
    ) -> UUID:
        """The stack left stopped by a failed run (``rollback_blocked``, ``hold_lost``, a start
        or origin restart not healthy, a stop closed by an administrator): a standalone
        ``stack.start`` HELD (it releases the hold; the listed containers when the agent no
        longer has it) on the stack's current node only (single node guarantee). In mode 3
        only after a fresh inventory of the arrival node shows no running container of the
        key (design, mode 3 failure table)."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            if r is None or r.operation_id is None:
                raise RestoreRefusedError("restore not found", code="not_found", status=404)
            parent = await db.get(Operation, r.operation_id)
            state = dict(r.result or {})
            hold_id = r.stop_operation_id or _uuid(state.get("stop_unknown") or "")
            # A cancelled run ends like a failed one when its restart was not healthy.
            if (
                parent is None
                or parent.status
                not in (OperationStatus.FAILED.value, OperationStatus.CANCELLED.value)
                or r.switched_at is not None
                or not (
                    (
                        parent.status == OperationStatus.FAILED.value
                        and parent.failure_reason in self._START_ANYWAY
                    )
                    or state.get("healthy") is False
                    or state.get("origin_not_healthy")
                    or state.get("stop_unknown")
                )
            ):
                raise RestoreRefusedError("nothing to start", code="not_applicable")
            if not (r.stopped_containers or hold_id):
                raise RestoreRefusedError("no container to start", code="not_applicable")
            full, target = r.mode == RestoreMode.FULL_STACK.value, r.target_node_id
            keys = {k for k in (r.expected_key, r.recreated_key) if k}
            create_sent = bool(state.get("portainer_create_sent"))
        if full and create_sent:
            # Decision of 1 Dec: a stack Portainer may still deploy on the arrival node would
            # run there too once the origin is started.
            await self._portainer_quiet(restore_id)
        if full:
            # The arrival node must answer now: a stored inventory may predate the recreate.
            if not self._connected(target):
                raise RestoreRefusedError(
                    "the arrival node is not connected: its containers cannot be checked",
                    code="arrival_unreachable",
                )
            asked = utcnow()
            if not await self._fresh_inventory(target, m.START_ANYWAY_INVENTORY):
                raise RestoreRefusedError(
                    "the arrival node did not send a new inventory; try again",
                    code="arrival_unreachable",
                )
        now = utcnow()
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            stack = await db.get(Stack, r.stack_id)
            if stack is None or stack.deleted_at is not None:
                raise RestoreRefusedError("stack not found", code="not_found", status=404)
            if full:
                row = await db.scalar(select(NodeInventory).where(NodeInventory.node_id == target))
                if row is None or row.received_at < asked - timedelta(seconds=1):
                    raise RestoreRefusedError(
                        "the arrival node did not send a new inventory; try again",
                        code="arrival_unreachable",
                    )
                running = [
                    c
                    for s in (row.content or {}).get("stacks") or []
                    if s.get("key") in keys
                    for c in s.get("containers") or []
                    if c.get("state") == "running"
                ]
                if running:
                    raise RestoreRefusedError(
                        "the arrival node still runs containers of the stack",
                        code="arrival_running",
                    )
            node_id = stack.node_id
            params: dict[str, Any] = {
                "stack_key": stack.key,
                "mode": "held" if hold_id else "listed",
                "containers": r.stopped_containers or [],
                "restore_restart_policy": True,
                "policies": (r.previous_policies or {}).get(str(node_id), []),
                "health_timeout_s": max(30, stack.health_timeout_minutes * 60),
            }
            if hold_id:
                params["hold_operation_id"] = str(hold_id)
            op = await self.create_child(
                db,
                type_=m.TYPE_STACK_START,
                node_id=node_id,
                stack_id=stack.id,
                restore_id=r.id,
                parent_id=None,
                requested_by=SYSTEM,
                params=params,
                now=now,
            )
            if confirm is not None:
                await confirm(db)
            op_id = op.id
            await db.commit()
        self.kick_child(op_id)
        return op_id

    async def _portainer_quiet(self, restore_id: UUID) -> None:
        """Start anyway after a create sent to Portainer: refused (``portainer_deploying``)
        unless Portainer says, now, that the stack failed, is gone, or is deployed (then the
        arrival node's inventory decides, as after any recreate). Portainer that cannot be
        read, a stack still deploying, or one not found by name too soon after the create
        (Portainer may not have stored it yet) all refuse."""
        refused = RestoreRefusedError(
            "Portainer may still deploy the stack on the arrival node: check it there first",
            code="portainer_deploying",
        )
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            assert r is not None
            stack = await db.get(Stack, r.stack_id)
            found = await self._portainer_access(db, r)
            stack_id = r.portainer_stack_id_created
            sent_at = self._create_sent_at(r)
        if found is None:
            raise refused
        access, endpoint, body = found
        assert body is not None
        name = str(body["name"])
        del body
        health = max(30, (stack.health_timeout_minutes if stack else 5) * 60)
        try:
            settled = await self._portainer_settle(
                access,
                endpoint,
                name,
                stack_id,
                timedelta(0),
                sent_at=sent_at,
                trust_after=m.portainer_deploy_wait(health),
            )
        except _ClosingError:
            raise refused from None
        if settled == "unknown":
            raise refused

    async def again(self, restore_id: UUID, requested_by: str, *, undo: bool = False) -> UUID:
        """ "Retry" (same choices) or "Restore the safety copy" (mode 1, the pre_restore copy,
        safety copy skipped): a new plan."""
        async with self.runtime.session_factory() as db:
            r = await db.get(Restore, restore_id)
            if r is None:
                raise RestoreRefusedError("restore not found", code="not_found", status=404)
            if undo and (r.mode != RestoreMode.IN_PLACE.value or r.safety_copy_id is None):
                raise RestoreRefusedError("this restore has no safety copy", code="no_safety_copy")
            stack_id, copy_id, mode, target = r.stack_id, r.copy_id, r.mode, r.target_node_id
            items = [dict(i) for i in r.items]
            route = r.recreate_route if r.route_reason == "chosen" else None
            safety = r.safety_copy_id
        if undo:
            assert safety is not None
            new = await self.create_plan(
                stack_id=stack_id,
                copy_id=safety,
                mode=mode,
                target_node_id=target,
                requested_by=requested_by,
            )
            async with self.runtime.session_factory() as db:
                r2 = await db.get(Restore, new, with_for_update=True)
                assert r2 is not None
                r2.skip_safety_copy = True
                r2.result = {"undo_of": str(restore_id)}
                await db.commit()
            return new
        if copy_id is None:
            raise RestoreRefusedError("the copy is gone", code="copy_gone")
        return await self.create_plan(
            stack_id=stack_id,
            copy_id=copy_id,
            mode=mode,
            target_node_id=target,
            requested_by=requested_by,
            items=items,
            route=route,
        )

    async def forget_claim(self, stack_id: UUID, claim_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            claim = await db.get(StackKeyClaim, claim_id, with_for_update=True)
            if claim is None or claim.stack_id != stack_id or claim.closed_at is not None:
                raise RestoreRefusedError("claim not found", code="not_found", status=404)
            if claim.kind != ClaimKind.REMNANT.value:
                raise RestoreRefusedError("only a remnant can be forgotten", code="not_remnant")
            if claim.migration_id is not None:
                from ferryway_central.db.models_migration import FINAL_STATES, StackMigration

                mig = await db.get(StackMigration, claim.migration_id)
                if mig is not None and mig.state not in FINAL_STATES:
                    # It is what stops the old stack if someone starts it again.
                    raise RestoreRefusedError(
                        "a migration of this stack is open", code="migration_open"
                    )
            claim.closed_at, claim.closed_reason = utcnow(), "forgotten"
            await db.commit()

    # --- remnants (point 31) ----------------------------------------------------------------

    async def stop_remnant(self, claim_id: UUID) -> None:
        """A remnant found running (or with a restart policy other than "no"): a standalone
        ``stack.stop`` RELOCATE, policy "no", audited, alerted. While the central is held
        after a recovery (stage 11) nothing is stopped: the claim may be one the old central
        closed after the catalog copy (it restored the stack back there); the alert says the
        stack is left running, at most once an hour."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            claim = await db.get(StackKeyClaim, claim_id, with_for_update=True)
            if (
                claim is None
                or claim.closed_at is not None
                or claim.kind != ClaimKind.REMNANT.value
            ):
                return
            if await self.runtime.recovery_hold.held(db):
                last = self._held_remnants.get(claim_id)
                if last is not None and now - last < m.REMNANT_RETRY:
                    return
                self._held_remnants[claim_id] = now
                held_ref = await self._claim_ref(db, claim)
                await db.rollback()
                await self.runtime.restore_alerts.stack_running_on_left_node(
                    held_ref, stopped=False
                )
                return
            busy = await db.scalar(
                select(Operation.id).where(
                    Operation.type == m.TYPE_STACK_STOP,
                    Operation.node_id == claim.node_id,
                    Operation.stack_id == claim.stack_id,
                    Operation.parent_id.is_(None),
                    Operation.status.in_(ACTIVE),
                )
            )
            if busy is not None:
                return
            prev = await remnants.last_stop(db, claim)
            if prev is not None and remnants.retry_later(prev, now):
                return
            op = await self.create_child(
                db,
                type_=m.TYPE_STACK_STOP,
                node_id=claim.node_id,
                stack_id=claim.stack_id,
                restore_id=claim.restore_id,
                parent_id=None,
                requested_by=SYSTEM,
                params={
                    "stack_key": claim.key,
                    "purpose": "relocate",
                    "set_restart_policy_no": True,
                    "remnant_claim": str(claim.id),
                },
                now=now,
            )
            ref = await self._claim_ref(db, claim, op.id)
            await audit.record(
                db,
                action="restore.remnant_stopped",
                target=f"stack:{claim.stack_id}",
                detail={
                    "node": str(claim.node_id),
                    "restore": str(claim.restore_id) if claim.restore_id else None,
                    "operation": str(op.id),
                },
            )
            op_id = op.id
            await db.commit()
        await self.runtime.restore_alerts.stack_running_on_left_node(ref)
        self.kick_child(op_id)

    async def _child_problem(self, db: AsyncSession, op: Operation) -> tuple[str, bool] | None:
        problem = await super()._child_problem(db, op)
        if problem is not None:
            return problem
        if op.parent_id is not None and op.restore_id is not None:
            # Point 3: a child for the origin goes out only while the origin is still the
            # stack's current node.
            r = await db.get(Restore, op.restore_id)
            if (
                r is not None
                and r.mode == RestoreMode.FULL_STACK.value
                and op.node_id == r.source_node_id
            ):
                stack = await db.get(Stack, r.stack_id)
                if stack is None or stack.node_id != op.node_id:
                    return "origin_moved", True
        claim_text = (op.params or {}).get("remnant_claim")
        if claim_text:
            claim = await db.get(StackKeyClaim, UUID(str(claim_text)))
            if claim is None or claim.closed_at is not None or claim.node_id != op.node_id:
                return "claim_closed", True
        return None
