"""The destination change of a stack (owner decision of 11 Dec; design
``docs/dev/destination-change-design.md``).

Two paths, chosen by the administrator at each change of a stack that has copies:

- **keep** (:func:`record_keep`): the stack's link moves to the new destination at once; its
  copies stay in the repository on the old destination, listed, kept by retention and
  restorable from there (their catalog rows keep their repository, hence their destination).
  Recorded as a ``destination.change`` operation that is already final.
- **move** (:meth:`DestinationChangeService.request_move`): a ``destination.change``
  operation run by the central, with the repository lock of both repositories (stage 9's
  two layers: the in-memory mark and an exclusive ``resource_locks`` row each) held from the
  request to the end. Steps:

  1. ``prepare``: open the new repository; create it with the old one's chunker parameters
     when it was never initialised (``init --copy-chunker-params``); write the plan (the live
     copies and their snapshot ids) into the operation.
  2. ``copy``: ``restic copy`` of those snapshot ids (restic skips what an earlier attempt
     already copied).
  3. ``verify``: list the new repository and map every copied snapshot (same ``original`` or
     id, same tree and time; a gap fails); then ``check --read-data`` limited to the copied
     snapshots (restic 0.20.0 checks the whole structure and reads every pack those snapshots
     use).
  4. ``switch``: one transaction moves the stack's link, rewrites the copies in place (new
     repository and snapshot ids: copy ids, pins, retention and restore drafts keep working)
     and records the old snapshot ids as rows of their own on the old repository, state
     ``forget_pending`` with the warning ``moved``.
  5. ``cleanup``: stage 9's forget step on the old repository (it forgets exactly those
     leftovers), then prune. A cleanup that cannot run leaves the leftovers to stage 9, which
     forgets them at its next run on that repository; the operation succeeds with a warning.

  Before ``switch`` nothing on the old side has changed: a failure or a cancel removes the
  snapshots copied so far from the new repository (the uncatalogued ones of this plan) and
  leaves the stack as it was. After ``switch`` a cancel is refused (``too_late``). At a central
  restart the operation keeps its lock rows, takes the in-memory marks again before any other
  service starts, removes restic's stale locks on both repositories and continues from its
  last finished step.

A central rebuilt from the catalog (recovery hold, owner decision of 11 Dec) never continues a
change that came with the catalog: the old central may still run it, or may have finished it
after the catalog was written (then the copies the stale catalog does not know are the only
ones left). :func:`close_inherited` ends such a change ``failed`` ``recovery_hold`` with no
restic command on either side and removes its lock rows; a new move is refused while held.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus, Stack
from ferryway_central.db.models_destinations import (
    Destination,
    DestinationRole,
    Repository,
    RepositoryStatus,
    StackDestination,
)
from ferryway_central.db.models_maintenance import UnknownSnapshot
from ferryway_central.db.models_operations import (
    LIVE_COPY_STATES,
    BackupCopy,
    CopyStatus,
    LockMode,
    LockResource,
    OperationStep,
    ResourceLock,
    StepState,
)
from ferryway_central.db.models_restore import Restore, RestoreState
from ferryway_central.db.models_restoretest import RestoreTest
from ferryway_central.destinations import grants, repositories
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.maintenance import check as checks
from ferryway_central.maintenance import forget as forgets
from ferryway_central.maintenance import prune as prunes
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance.locks import BusyError, repository_problem, wake_backups
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

TYPE_CHANGE = "destination.change"
MODE_MOVE = "move"
MODE_KEEP = "keep"
STEPS = (("prepare", 1), ("copy", 2), ("verify", 3), ("switch", 4), ("cleanup", 5))
POSITION = dict(STEPS)
MOVED = "moved"
"""Warning of the row that keeps a moved copy's old snapshot ids on the old repository until
they are forgotten."""
LEFTOVER_STATES = (CopyStatus.FORGET_PENDING.value, CopyStatus.FORGOTTEN.value)
OPEN = (OperationStatus.PENDING.value, OperationStatus.RUNNING.value)
FINAL = (
    OperationStatus.SUCCEEDED.value,
    OperationStatus.FAILED.value,
    OperationStatus.CANCELLED.value,
    OperationStatus.SKIPPED.value,
)
BACKUP_UNFINISHED = (*OPEN, OperationStatus.SENT.value, OperationStatus.UNKNOWN.value)
COPY_BATCH = 50
"""Snapshot ids per ``restic copy`` call (data and metadata ids, 64 characters each)."""
FORGET_BATCH = 100
COPY_TIMEOUT = 24 * 3600.0
VERIFY_TIMEOUT = 24 * 3600.0
PRUNE_TIMEOUT = repositories.MAINTENANCE_TIMEOUT
BUSY_RETRY = 30.0
"""Seconds between two attempts to take the locks again after a restart."""
DEADLINE = timedelta(days=7)
"""``deadline_at`` of the operation (no sweep acts on it; shown only)."""
NOT_SOURCE = (
    RepositoryStatus.MISSING.value,
    RepositoryStatus.PASSWORD_MISMATCH.value,
    RepositoryStatus.UNREACHABLE.value,
)


# --- reads shared with the API --------------------------------------------------------------


async def open_change(db: AsyncSession, stack_id: UUID) -> Operation | None:
    """The stack's destination change still in progress, if any."""
    return await db.scalar(
        select(Operation)
        .where(
            Operation.type == TYPE_CHANGE,
            Operation.stack_id == stack_id,
            Operation.status.in_(OPEN),
        )
        .limit(1)
    )


async def repository_of(
    db: AsyncSession, stack_id: UUID, destination_id: UUID
) -> Repository | None:
    return await db.scalar(
        select(Repository).where(
            Repository.stack_id == stack_id, Repository.destination_id == destination_id
        )
    )


async def live_copies(db: AsyncSession, repository_id: UUID) -> list[BackupCopy]:
    return list(
        await db.scalars(
            select(BackupCopy)
            .where(
                BackupCopy.repository_id == repository_id,
                BackupCopy.status.in_(LIVE_COPY_STATES),
            )
            .order_by(BackupCopy.created_at, BackupCopy.id)
        )
    )


async def backup_in_flight(db: AsyncSession, stack_id: UUID, repository_id: UUID) -> bool:
    """A backup of the stack bound to ``repository_id`` (past its preparation) that has not
    finished, or whose outcome is unknown: its copy may still appear there."""
    found = await db.scalar(
        select(Operation.id)
        .where(
            Operation.type == "backup",
            Operation.stack_id == stack_id,
            Operation.repository_id == repository_id,
            Operation.status.in_(BACKUP_UNFINISHED),
        )
        .limit(1)
    )
    return found is not None


async def backup_bound_pending(db: AsyncSession, stack_id: UUID, repository_id: UUID) -> bool:
    """A backup of the stack still ``pending`` that has already been bound to
    ``repository_id`` (its start claimed it): it may have written there already."""
    found = await db.scalar(
        select(Operation.id)
        .where(
            Operation.type == "backup",
            Operation.stack_id == stack_id,
            Operation.repository_id == repository_id,
            Operation.status == OperationStatus.PENDING.value,
        )
        .limit(1)
    )
    return found is not None


async def is_switched(db: AsyncSession, operation_id: UUID) -> bool:
    state = await db.scalar(
        select(OperationStep.state).where(
            OperationStep.operation_id == operation_id, OperationStep.name == "switch"
        )
    )
    return state == StepState.DONE.value


async def swap_origins(db: AsyncSession, repository_id: UUID) -> None:
    """The copies of the new main repository become the originals, and their counterparts
    elsewhere the copies of them: a backup stays one line, and the old main destination can be
    chosen as the second one later without copying everything again."""
    rows = list(
        await db.execute(
            select(BackupCopy.id, BackupCopy.origin_copy_id).where(
                BackupCopy.repository_id == repository_id, BackupCopy.origin_copy_id.is_not(None)
            )
        )
    )
    for new_id, old_id in rows:
        await db.execute(
            update(BackupCopy)
            .where(
                (BackupCopy.id == old_id) | (BackupCopy.origin_copy_id == old_id),
                BackupCopy.id != new_id,
            )
            .values(origin_copy_id=new_id)
        )
    await db.execute(
        update(BackupCopy)
        .where(BackupCopy.repository_id == repository_id)
        .values(origin_copy_id=None)
    )


async def record_keep(
    db: AsyncSession,
    *,
    stack_id: UUID,
    from_destination_id: UUID,
    to_destination_id: UUID,
    repository_id: UUID,
    copies: int,
    requested_by: str,
) -> Operation:
    """The "keep" path as a final operation in the caller's transaction (the caller moves the
    link and commits)."""
    now = utcnow()
    op = Operation(
        type=TYPE_CHANGE,
        node_id=None,
        stack_id=stack_id,
        status=OperationStatus.SUCCEEDED.value,
        requested_by=requested_by,
        params={
            "mode": MODE_KEEP,
            "from_destination_id": str(from_destination_id),
            "to_destination_id": str(to_destination_id),
            "source_repository_id": str(repository_id),
        },
        deadline_at=now,
        repository_id=repository_id,
        created_at=now,
        started_at=now,
        finished_at=now,
        result={"mode": MODE_KEEP, "kept": copies},
    )
    db.add(op)
    await db.flush()
    await st.set_step(
        db, op.id, "switch", POSITION["switch"], StepState.DONE, f"copies_kept:{copies}"
    )
    return op


RECOVERY_HOLD = "recovery_hold"


async def held(runtime: Runtime, db: AsyncSession) -> bool:
    """The recovery hold of a central rebuilt from the catalog (owner decision of 11 Dec), read
    in the caller's transaction (``Runtime.recovery_hold``). No move starts while held, so every
    change open then came with the catalog."""
    return await runtime.recovery_hold.held(db)


async def close_inherited(
    session_factory: Callable[[], Any], only: Iterable[UUID] | None = None
) -> tuple[int, set[UUID]]:
    """End every open destination change (or those in ``only``) as ``failed``
    ``recovery_hold``: after a restore from the catalog they belong to the old central. No undo
    and no restic command on either repository (the stale catalog does not know what the old
    central copied or switched since); their lock rows are removed. Returns the number closed
    and the repositories whose rows were removed (the caller releases any in-memory mark it
    took for them)."""
    now = utcnow()
    repositories_freed: set[UUID] = set()
    closed = 0
    async with session_factory() as db:
        query = select(Operation).where(Operation.type == TYPE_CHANGE, Operation.status.in_(OPEN))
        if only is not None:
            query = query.where(Operation.id.in_(list(only) or [UUID(int=0)]))
        for op in list(await db.scalars(query)):
            repositories_freed |= set(
                await db.scalars(
                    select(ResourceLock.resource_id).where(ResourceLock.operation_id == op.id)
                )
            )
            await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op.id))
            await _close_steps(db, op.id, StepState.SKIPPED)
            op.status = OperationStatus.FAILED.value
            op.failure_reason = RECOVERY_HOLD
            op.finished_at = now
            op.detail = None
            await st.log_line(
                db,
                op.id,
                "warn",
                "this change was open in the catalog the central was rebuilt from: it was closed "
                "without any step on the repositories; check both destinations and start a new "
                "move if needed",
            )
            await audit.record(
                db,
                action="stack.destination.change",
                outcome="failure",
                target=f"stack:{op.stack_id}",
                detail={"operation": str(op.id), "state": op.status, "reason": RECOVERY_HOLD},
            )
            closed += 1
        await db.commit()
    return closed, repositories_freed


async def _close_steps(db: AsyncSession, op_id: UUID, state: StepState) -> None:
    now = utcnow()
    await db.execute(
        update(OperationStep)
        .where(
            OperationStep.operation_id == op_id,
            OperationStep.state.in_((StepState.PENDING.value, StepState.RUNNING.value)),
        )
        .values(state=state.value, finished_at=now)
    )


# --- mapping ----------------------------------------------------------------------------------


def snapshot_key(snap: dict[str, Any]) -> str:
    """What a copy shares with its source: restic sets ``original`` on a copied snapshot to the
    source's ``original``, or to the source's id when it has none (restic 0.20.0, checked:
    a copy of a copy names the first snapshot)."""
    return str(snap.get("original") or snap.get("id") or "")


def build_mapping(
    source: dict[str, dict[str, Any]], target: Iterable[dict[str, Any]], ids: Iterable[str]
) -> tuple[dict[str, str], list[str]]:
    """Source snapshot id → target snapshot id for ``ids``, and the ids with no single match
    (same key, same tree, same time)."""
    by_key: dict[str, list[dict[str, Any]]] = {}
    for snap in target:
        by_key.setdefault(snapshot_key(snap), []).append(snap)
    mapping: dict[str, str] = {}
    missing: list[str] = []
    for sid in ids:
        src = source.get(sid)
        if src is None:
            missing.append(sid)
            continue
        found = [
            t
            for t in by_key.get(snapshot_key(src), [])
            if t.get("tree") == src.get("tree") and t.get("time") == src.get("time")
        ]
        if len(found) != 1:
            missing.append(sid)
            continue
        mapping[sid] = str(found[0].get("id"))
    return mapping, missing


def side_reason(side: str, problem: str | None) -> str:
    """``source_*`` / ``target_*`` failure code of a repository that could not be listed or
    opened: ``missing``, ``password_mismatch`` or ``unreachable`` (timeouts and lock
    failures included)."""
    if problem == "repository_missing":
        return f"{side}_missing"
    if problem == "password_mismatch":
        return f"{side}_password_mismatch"
    return f"{side}_unreachable"


def _exit_problem(result: mr.Result) -> str:
    if result.timed_out:
        return "timeout"
    if result.code == mr.EXIT_MISSING:
        return "repository_missing"
    if result.code == mr.EXIT_WRONG_PASSWORD:
        return "password_mismatch"
    return "unreachable"


# --- the service -----------------------------------------------------------------------------


class DestinationChangeService:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self._runners: dict[UUID, asyncio.Task[None]] = {}
        self._work: dict[UUID, asyncio.Task[str | None]] = {}
        self._resume: list[UUID] = []
        self._closing = False

    @property
    def access(self) -> mr.ResticAccess:
        return self.runtime.maintenance_access or mr.DestinationAccess(self.runtime)

    # --- lifecycle ---------------------------------------------------------------------------

    async def recover(self) -> int:
        """Startup, before any service that touches a repository starts: an open change keeps
        its lock rows and takes the in-memory marks again (no grant and no central writer may
        slip in); one that never took both locks, or never left ``pending`` (the request was
        cut short before its step-up code was spent), is failed. Lock rows a finished change
        left behind (a stop between its end and its release) are removed. While the recovery
        hold is set every open change came with the catalog: it is closed, never resumed
        (:func:`close_inherited`). Runners start in :meth:`start`."""
        now = utcnow()
        async with self.runtime.session_factory() as db:
            await db.execute(
                delete(ResourceLock).where(
                    ResourceLock.operation_id.in_(
                        select(Operation.id).where(
                            Operation.type == TYPE_CHANGE, Operation.status.notin_(OPEN)
                        )
                    )
                )
            )
            on_hold = await held(self.runtime, db)
            await db.commit()
        if on_hold:
            closed, _ = await close_inherited(self.runtime.session_factory)
            if closed:
                log.warning(
                    "%d destination changes of the restored catalog were open: closed, not "
                    "resumed (recovery hold)",
                    closed,
                )
            return 0
        async with self.runtime.session_factory() as db:
            ops = list(
                await db.scalars(
                    select(Operation).where(
                        Operation.type == TYPE_CHANGE, Operation.status.in_(OPEN)
                    )
                )
            )
            for op in ops:
                rows = list(
                    await db.scalars(
                        select(ResourceLock.resource_id).where(
                            ResourceLock.operation_id == op.id,
                            ResourceLock.resource_type == LockResource.REPOSITORY.value,
                        )
                    )
                )
                if len(rows) < 2 or op.status == OperationStatus.PENDING.value:
                    await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op.id))
                    await _close_steps(db, op.id, StepState.SKIPPED)
                    op.status = OperationStatus.FAILED.value
                    op.failure_reason = "interrupted"
                    op.finished_at = now
                    continue
                for repository_id in rows:
                    LOCKS.mark(repository_id)
                self._resume.append(op.id)
            await db.commit()
        return len(self._resume)

    async def start(self) -> None:
        resume, self._resume = self._resume, []
        if not resume:
            return
        async with self.runtime.session_factory() as db:
            on_hold = await held(self.runtime, db)
        if on_hold:  # set since recover(): the changes are the old central's
            _, freed = await close_inherited(self.runtime.session_factory, resume)
            for repository_id in freed:
                LOCKS.release(repository_id)
            return
        for op_id in resume:
            self._spawn(op_id, resumed=True)

    async def close(self) -> None:
        """Shutdown: runners stop where they are; their operations continue at the next start."""
        self._closing = True
        tasks = [*self._work.values(), *self._runners.values()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _spawn(self, op_id: UUID, *, resumed: bool = False) -> None:
        self._runners[op_id] = asyncio.create_task(self._run(op_id, resumed=resumed))

    async def wait(self, op_id: UUID) -> None:
        """Until the runner of ``op_id`` has ended (tests)."""
        task = self._runners.get(op_id)
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)

    # --- request ------------------------------------------------------------------------------

    async def request_move(
        self,
        stack_id: UUID,
        destination_id: UUID,
        *,
        requested_by: str,
        on_created: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> UUID:
        """Check, create the operation, take both repository locks, then run ``on_created``
        in a transaction of its own (the API spends the step-up code there: a refusal before it
        leaves the code unspent) and start. Refusals are :class:`DestinationError`; on any
        failure the operation and the locks taken so far are removed again."""
        if await self.runtime.rounds_gate.busy():
            raise DestinationError(
                "a backup round is running; move the copies when it has finished",
                code="rounds_running",
            )
        async with self.runtime.session_factory() as db:
            if await held(self.runtime, db):
                raise DestinationError(
                    "this central was rebuilt from a catalog copy: copies are not moved until "
                    "an administrator confirms that the old central is off",
                    code=RECOVERY_HOLD,
                )
            stack = await db.get(Stack, stack_id)
            if stack is None or stack.deleted_at is not None:
                raise DestinationError("stack not found", code="not_found", status=404)
            dest = await db.get(Destination, destination_id)
            if dest is None:
                raise DestinationError("destination not found", code="not_found", status=404)
            if dest.role != DestinationRole.PRIMARY.value:
                raise DestinationError("not a primary destination", code="role_not_supported")
            if not dest.enabled:
                raise DestinationError("the destination is disabled", code="destination_disabled")
            link = await db.get(StackDestination, stack_id)
            if link is None or link.destination_id == dest.id:
                raise DestinationError(
                    "the stack already uses this destination", code="same_destination"
                )
            if await open_change(db, stack_id) is not None:
                raise DestinationError(
                    "a destination change of this stack is in progress",
                    code="destination_change_running",
                )
            old_dest = await db.get(Destination, link.destination_id)
            if old_dest is None or not old_dest.enabled:
                raise DestinationError(
                    "the stack's current destination is disabled", code="source_disabled"
                )
            source = await repository_of(db, stack_id, link.destination_id)
            copies = await live_copies(db, source.id) if source is not None else []
            if source is None or not copies:
                raise DestinationError(
                    "the stack has no copies on its current destination; choose the new one "
                    "directly",
                    code="no_copies",
                )
            if source.restic_id is None or source.status in NOT_SOURCE:
                raise DestinationError(
                    "the stack's repository on its current destination cannot be opened",
                    code="source_not_ready",
                )
            target = await repository_of(db, stack_id, dest.id)
            if (
                target is not None
                and target.restic_id is not None
                and target.status not in (RepositoryStatus.READY.value,)
            ):
                raise DestinationError(
                    "the stack's repository on the new destination is not ready",
                    code="target_not_ready",
                )
            in_use = await self.runtime.copies_in_use.open_copies(db, source.id)
            if in_use & {c.id for c in copies}:
                raise DestinationError(
                    "a restore in progress uses a copy of this stack", code="copy_in_use"
                )
            if await backup_bound_pending(db, stack_id, source.id):
                # Bound to the old repository and still pending: its snapshot may be there
                # already with no copy row (a definition-only copy is written by the central
                # while its operation stays pending; after a restart it gives its locks back),
                # so the plan would leave it behind. Sent, running and unknown backups are
                # refused by the lock layer (see Locks).
                raise DestinationError(
                    "a backup of this stack is writing to its current destination; move the "
                    "copies when it has finished",
                    code="backup_in_progress",
                )
            from_id, source_id = link.destination_id, source.id
            target_existed = target is not None
        target = await repositories.repository_row(self.runtime, stack_id, destination_id)
        # A row this request created is removed again if the request does not start: an empty
        # row would block edits of the destination's folder (``destination_has_repositories``).
        fresh = None if target_existed else target.id
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = Operation(
                type=TYPE_CHANGE,
                node_id=None,
                stack_id=stack_id,
                status=OperationStatus.PENDING.value,
                requested_by=requested_by,
                params={
                    "mode": MODE_MOVE,
                    "from_destination_id": str(from_id),
                    "to_destination_id": str(destination_id),
                    "source_repository_id": str(source_id),
                    "target_repository_id": str(target.id),
                },
                deadline_at=now + DEADLINE,
                repository_id=source_id,
                created_at=now,
            )
            db.add(op)
            await db.flush()
            for name, position in STEPS:
                await st.set_step(db, op.id, name, position, StepState.PENDING)
            op_id = op.id
            await db.commit()
        repository_ids = [source_id, target.id]
        try:
            await self._take(op_id, repository_ids)
        except BaseException as err:
            await self._withdraw(op_id, fresh)
            if isinstance(err, BusyError):
                raise DestinationError(
                    "a backup, restore or maintenance is using one of the two repositories; "
                    "try again when it has finished",
                    code="repository_busy" if err.reason == "busy" else "outcome_unknown",
                ) from None
            raise
        try:
            await self._target_still_there(destination_id, target.id)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._release(op_id, repository_ids)
            await self._withdraw(op_id, fresh)
            raise
        if on_created is not None:
            try:
                async with self.runtime.session_factory() as db:
                    await on_created(db)
                    await db.commit()
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._release(op_id, repository_ids)
                await self._withdraw(op_id, fresh)
                raise
        self._spawn(op_id)
        return op_id

    async def _target_still_there(self, destination_id: UUID, repository_id: UUID) -> None:
        """A delete of the new destination that ran before the operation was stored (it is
        refused once the operation exists) took the destination and its empty repository row
        with it: refused as ``destination_removed``."""
        async with self.runtime.session_factory() as db:
            dest = await db.get(Destination, destination_id)
            repo = await db.get(Repository, repository_id)
            if dest is None or repo is None or repo.destination_id != destination_id:
                raise DestinationError(
                    "the destination was removed meanwhile",
                    code=repositories.DESTINATION_REMOVED,
                )

    async def _withdraw(self, op_id: UUID, fresh_repository_id: UUID | None = None) -> None:
        """Remove a request that did not start (its lock rows, steps and operation), and the
        target repository row it created while nothing else uses it yet (never initialised, no
        copy, no lock, no operation). A failure here is logged: the next start fails the
        operation, which never left ``pending``."""
        try:
            async with self.runtime.session_factory() as db:
                await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op_id))
                await db.execute(delete(OperationStep).where(OperationStep.operation_id == op_id))
                await db.execute(delete(Operation).where(Operation.id == op_id))
                if fresh_repository_id is not None:
                    await _remove_unused_repository(db, fresh_repository_id)
                await db.commit()
        except Exception:
            log.exception("destination change %s: the refused request could not be removed", op_id)

    # --- cancel -------------------------------------------------------------------------------

    async def cancel(self, op_id: UUID) -> str:
        """Before ``switch``: stop and undo (the operation ends ``cancelled``). After it the
        copies have moved and only the old ones remain to remove: ``too_late``."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None or op.type != TYPE_CHANGE:
                raise DestinationError("operation not found", code="not_found", status=404)
            if op.status not in OPEN:
                return op.status
            # The UPDATE first: it serialises with the switch transaction, which updates the
            # operation row before it marks its step.
            await db.execute(
                update(Operation)
                .where(
                    Operation.id == op_id,
                    Operation.cancel_requested_at.is_(None),
                    Operation.status.in_(OPEN),
                )
                .values(cancel_requested_at=utcnow())
            )
            if await is_switched(db, op_id):
                await db.rollback()
                raise DestinationError(
                    "the copies have moved already; the old ones are being removed",
                    code="too_late",
                )
            await db.commit()
        work = self._work.get(op_id)
        if work is not None:
            work.cancel()
        return OperationStatus.RUNNING.value

    # --- locks --------------------------------------------------------------------------------

    async def _take(self, op_id: UUID, repository_ids: list[UUID]) -> None:
        """Both repositories, in a fixed order, both layers each (as
        :func:`ferryway_central.maintenance.locks.hold`); all or none. Rows this operation
        already holds count as taken (after a restart)."""
        taken: list[UUID] = []
        try:
            for repository_id in sorted(set(repository_ids), key=str):
                async with LOCKS.guard(repository_id):
                    own = await self._holds(op_id, repository_id)
                    if not own and (
                        LOCKS.in_maintenance(repository_id) or LOCKS.has_writers(repository_id)
                    ):
                        raise BusyError("busy")
                    if not own:
                        try:
                            await self._take_row(op_id, repository_id)
                        except OperationalError as err:
                            if "database is locked" in str(err.orig):
                                raise BusyError("busy") from None
                            raise
                    LOCKS.mark(repository_id)
                taken.append(repository_id)
        except BaseException:
            # Any failure (busy, a lost database connection, a lock timeout): give back what
            # was taken, so no repository stays held by an operation without a runner.
            with contextlib.suppress(Exception):
                await self._release(op_id, taken)
            raise

    async def _holds(self, op_id: UUID, repository_id: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            return (
                await db.scalar(
                    select(func.count())
                    .select_from(ResourceLock)
                    .where(
                        ResourceLock.operation_id == op_id,
                        ResourceLock.resource_id == repository_id,
                    )
                )
                or 0
            ) > 0

    async def _take_row(self, op_id: UUID, repository_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            held = await grants.held_on_repository(db, repository_id)
            if held:
                statuses = set(
                    await db.scalars(select(Operation.status).where(Operation.id.in_(held)))
                )
                raise BusyError(
                    "outcome_unknown" if OperationStatus.UNKNOWN.value in statuses else "busy"
                )
            await db.execute(
                select(Repository.id).where(Repository.id == repository_id).with_for_update()
            )
            problem = await repository_problem(db, repository_id, op_id)
            if problem is not None:
                await db.rollback()
                raise BusyError(problem)
            db.add(
                ResourceLock(
                    resource_type=LockResource.REPOSITORY.value,
                    resource_id=repository_id,
                    operation_id=op_id,
                    mode=LockMode.EXCLUSIVE.value,
                    acquired_at=utcnow(),
                )
            )
            await db.commit()

    async def _release(self, op_id: UUID, repository_ids: list[UUID]) -> None:
        try:
            async with self.runtime.session_factory() as db:
                await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op_id))
                await db.commit()
        finally:
            for repository_id in repository_ids:
                LOCKS.release(repository_id)
            for repository_id in repository_ids:
                with contextlib.suppress(Exception):
                    await wake_backups(self.runtime, repository_id)

    # --- the run ------------------------------------------------------------------------------

    async def _run(self, op_id: UUID, *, resumed: bool) -> None:
        try:
            await self._drive(op_id, resumed=resumed)
        except asyncio.CancelledError:
            if self._closing:
                raise
            log.error("destination change %s stopped unexpectedly", op_id)
        except Exception:
            log.exception("destination change %s failed", op_id)
            await self._give_up(op_id)
        finally:
            self._runners.pop(op_id, None)

    async def _give_up(self, op_id: UUID) -> None:
        """An unexpected error outside the steps' own handling: before the switch the new side
        is undone and the operation fails; after it the copies have moved, so it succeeds with
        a warning (the leftovers wait for stage 9). The locks are released either way."""
        try:
            source, target, _params = await self._ids(op_id)
            async with self.runtime.session_factory() as db:
                switched = await is_switched(db, op_id)
            if switched:
                await self._end(op_id, OperationStatus.SUCCEEDED, None, warnings=1)
            else:
                with contextlib.suppress(Exception):
                    await self._undo_target(op_id, target)
                await self._end(op_id, OperationStatus.FAILED, "internal_error")
            await self._release(op_id, [source, target])
        except Exception:
            log.exception("destination change %s: could not close the operation", op_id)

    async def _ids(self, op_id: UUID) -> tuple[UUID, UUID, dict[str, Any]]:
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            params = dict(op.params or {})
        return (
            UUID(params["source_repository_id"]),
            UUID(params["target_repository_id"]),
            params,
        )

    async def _drive(self, op_id: UUID, *, resumed: bool) -> None:
        source, target, _params = await self._ids(op_id)
        if resumed:
            while True:
                try:
                    await self._take(op_id, [source, target])
                    break
                except BusyError:
                    await asyncio.sleep(BUSY_RETRY)
            # Every restic process of the previous run is gone and both layers are held: any
            # lock left on the two repositories is stale (stage 9, "Stale restic locks").
            for repository_id in (source, target):
                try:
                    async with self.access.repository(repository_id) as cmd:
                        await st.unlock(
                            self.runtime,
                            cmd,
                            st.repository_target(repository_id),
                            op_id,
                            reason="interrupted",
                        )
                except mr.AccessError as err:
                    # The step that needs the repository reports it; a stale lock found then
                    # is removed by run_with_unlock.
                    log.warning("destination change %s: no unlock (%s)", op_id, err.code)
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(Operation)
                .where(Operation.id == op_id, Operation.status == OperationStatus.PENDING.value)
                .values(status=OperationStatus.RUNNING.value, started_at=utcnow())
            )
            switched = await is_switched(db, op_id)
            await db.commit()
        if not switched:
            work = asyncio.create_task(self._before_switch(op_id, source, target))
            self._work[op_id] = work
            try:
                reason = await work
            except asyncio.CancelledError:
                if self._closing:
                    raise
                reason = "cancelled"
            except Exception:
                log.exception("destination change %s failed", op_id)
                reason = "internal_error"
            finally:
                self._work.pop(op_id, None)
            if reason is not None:
                await self._undo_target(op_id, target)
                if reason == "cancelled":
                    await self._end(op_id, OperationStatus.CANCELLED, None)
                else:
                    await self._end(op_id, OperationStatus.FAILED, reason)
                await self._release(op_id, [source, target])
                return
        warnings = await self._cleanup(op_id, source)
        await self._end(op_id, OperationStatus.SUCCEEDED, None, warnings=warnings)
        await self._release(op_id, [source, target])

    async def _cancel_requested(self, op_id: UUID) -> bool:
        async with self.runtime.session_factory() as db:
            at = await db.scalar(select(Operation.cancel_requested_at).where(Operation.id == op_id))
        return at is not None

    async def _step(
        self, op_id: UUID, name: str, state: StepState, message: str | None = None
    ) -> None:
        async with self.runtime.session_factory() as db:
            await st.set_step(db, op_id, name, POSITION[name], state, message)
            await db.commit()

    async def _log(self, op_id: UUID, level: str, text: str) -> None:
        async with self.runtime.session_factory() as db:
            await st.log_line(db, op_id, level, text)
            await db.commit()

    async def _fail_step(self, op_id: UUID, name: str, reason: str) -> str:
        await self._step(op_id, name, StepState.FAILED, reason)
        return reason

    async def _before_switch(self, op_id: UUID, source: UUID, target: UUID) -> str | None:
        """Steps 1 to 4; a reason code when the change stops before the switch."""
        if await self._cancel_requested(op_id):
            return "cancelled"
        await self._step(op_id, "prepare", StepState.RUNNING)
        try:
            problem = await self.prepare_target(op_id, source, target)
        except mr.AccessError as err:
            problem = await self._unusable(op_id, err, source=source)
        if problem is not None:
            return await self._fail_step(op_id, "prepare", problem)
        plan = await self._plan(op_id, source)
        await self._step(op_id, "prepare", StepState.DONE, f"copies_to_move:{len(plan)}")

        # 2. copy
        if await self._cancel_requested(op_id):
            return "cancelled"
        await self._step(op_id, "copy", StepState.RUNNING)
        try:
            async with self.access.repository(source) as scmd:
                listing, problem = await forgets.list_snapshots(scmd)
        except mr.AccessError as err:
            return await self._fail_step(
                op_id, "copy", await self._unusable(op_id, err, side="source")
            )
        if listing is None:
            return await self._fail_step(op_id, "copy", side_reason("source", problem))
        source_snaps = {str(s.get("id", "")): s for s in listing.snapshots}
        ids = [i for c in plan for i in (c["data"], c["meta"]) if i]
        absent = [i for i in ids if i not in source_snaps]
        if absent:
            await self._log(
                op_id, "error", f"{len(absent)} snapshots of the plan are not in the repository"
            )
            return await self._fail_step(op_id, "copy", "source_snapshot_missing")
        await self._store_keys(op_id, {i: snapshot_key(source_snaps[i]) for i in ids})
        try:
            async with self.access.pair(source, target) as pcmd:
                for at in range(0, len(ids), COPY_BATCH):
                    batch = ids[at : at + COPY_BATCH]
                    result = await st.run_with_unlock(
                        self.runtime,
                        pcmd,
                        st.repository_target(target),
                        "copy",
                        *batch,
                        timeout=COPY_TIMEOUT,
                        operation_id=op_id,
                    )
                    if result.code != 0 or result.timed_out:
                        line = mr.safe_line(result, pcmd.hidden)
                        await self._log(op_id, "error", "copy: " + line)
                        reason = "copy_timeout" if result.timed_out else "copy_failed"
                        return await self._fail_step(op_id, "copy", reason)
        except mr.AccessError as err:
            return await self._fail_step(
                op_id, "copy", await self._unusable(op_id, err, source=source)
            )
        await self._step(op_id, "copy", StepState.DONE, f"snapshots_copied:{len(ids)}")

        # 3. verify
        if await self._cancel_requested(op_id):
            return "cancelled"
        await self._step(op_id, "verify", StepState.RUNNING)
        try:
            async with self.access.repository(target) as tcmd:
                after, problem = await forgets.list_snapshots(tcmd)
                if after is None:
                    return await self._fail_step(op_id, "verify", side_reason("target", problem))
                mapping, missing = build_mapping(source_snaps, after.snapshots, ids)
                if missing:
                    await self._log(
                        op_id,
                        "error",
                        f"{len(missing)} snapshots have no copy in the new repository",
                    )
                    return await self._fail_step(op_id, "verify", "mapping_incomplete")
                new_ids = sorted(set(mapping.values()))
                result = await st.run_with_unlock(
                    self.runtime,
                    tcmd,
                    st.repository_target(target),
                    "check",
                    "--json",
                    "--read-data",
                    *new_ids,
                    timeout=VERIFY_TIMEOUT,
                    operation_id=op_id,
                )
                verdict = checks.classify(result, tcmd.hidden)
        except mr.AccessError as err:
            return await self._fail_step(
                op_id, "verify", await self._unusable(op_id, err, side="target")
            )
        if verdict.outcome.value != "passed":
            await self._log(
                op_id,
                "error",
                f"check of the copied snapshots: {verdict.reason}"
                + (f" ({verdict.num_errors} errors)" if verdict.num_errors else ""),
            )
            if verdict.reason in ("check_errors", "check_aborted"):
                await repositories.record_check(
                    self.runtime, target, False, f"destination change: {verdict.reason}"
                )
            return await self._fail_step(op_id, "verify", "verify_failed")
        await self._step(op_id, "verify", StepState.DONE, f"snapshots_verified:{len(new_ids)}")

        # 4. switch
        return await self._switch(op_id, source, target, plan, mapping)

    async def _unusable(
        self,
        op_id: UUID,
        err: mr.AccessError,
        *,
        side: str | None = None,
        source: UUID | None = None,
    ) -> str:
        """``source_unreachable`` / ``target_unreachable`` for a repository the central could
        not open (its destination disabled or removed, its rclone process down). For a command
        on both repositories the side is the one that does not open alone."""
        if side is None:
            side = "target"
            if source is not None:
                try:
                    async with self.access.repository(source):
                        pass
                except mr.AccessError:
                    side = "source"
        old_new = "old" if side == "source" else "new"
        await self._log(
            op_id, "error", f"the {old_new} destination cannot be used now ({err.code})"
        )
        return side_reason(side, None)

    async def prepare_target(self, op_id: UUID, source: UUID, target: UUID) -> str | None:
        """Open the new repository; initialise it with the old one's chunker parameters when
        it never was (deduplication between copied and new data, restic docs "Copying
        snapshots between repositories")."""
        async with self.runtime.session_factory() as db:
            repo = await db.get(Repository, target)
            assert repo is not None
            stored = repo.restic_id
        async with self.access.repository(target) as tcmd:
            result = await mr.run(
                tcmd, "cat", "config", "--json", "--no-lock", timeout=mr.PROBE_TIMEOUT
            )
            hidden = tcmd.hidden
        if result.code == mr.EXIT_MISSING and stored is None:
            async with self.access.pair(source, target) as pcmd:
                init = await mr.run(pcmd, "init", "--copy-chunker-params", timeout=mr.PROBE_TIMEOUT)
            if init.code != 0 or init.timed_out:
                await self._log(op_id, "error", "init: " + mr.safe_line(init, pcmd.hidden))
                return "target_init_failed"
            await self._log(op_id, "info", "the repository on the new destination was created")
            async with self.access.repository(target) as tcmd:
                result = await mr.run(
                    tcmd, "cat", "config", "--json", "--no-lock", timeout=mr.PROBE_TIMEOUT
                )
        if result.code != 0 or result.timed_out:
            await self._log(op_id, "error", "open: " + mr.safe_line(result, hidden))
            return side_reason("target", _exit_problem(result))
        try:
            config = json.loads(result.out)
        except ValueError:
            config = None
        if not isinstance(config, dict):
            return "target_unreachable"
        found = str(config.get("id", ""))[:64] or None
        if stored is not None and found != stored:
            return "target_mismatch"
        async with self.runtime.session_factory() as db:
            repo = await db.get(Repository, target)
            assert repo is not None
            repo.restic_id = found
            repo.chunker_polynomial = str(config.get("chunker_polynomial", ""))[:32] or None
            version = config.get("version")
            repo.repo_version = version if isinstance(version, int) else None
            if repo.status != RepositoryStatus.CHECK_FAILED.value:
                repo.status = RepositoryStatus.READY.value
            await db.commit()
        return None

    async def _plan(self, op_id: UUID, source: UUID) -> list[dict[str, Any]]:
        """The live copies of the old repository, written once into the operation (both
        locks are held: no copy is added or removed meanwhile)."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            params = dict(op.params or {})
            if isinstance(params.get("copies"), list):
                return list(params["copies"])
            plan = [
                {"id": str(c.id), "data": c.data_snapshot_id, "meta": c.meta_snapshot_id}
                for c in await live_copies(db, source)
            ]
            op.params = {**params, "copies": plan}
            await st.log_line(db, op_id, "info", f"plan: {len(plan)} copies")
            await db.commit()
        return plan

    async def _store_keys(self, op_id: UUID, keys: dict[str, str]) -> None:
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            op.params = {**(op.params or {}), "keys": keys}
            await db.commit()

    async def _switch(
        self,
        op_id: UUID,
        source: UUID,
        target: UUID,
        plan: list[dict[str, Any]],
        mapping: dict[str, str],
    ) -> str | None:
        now = utcnow()
        await self._step(op_id, "switch", StepState.RUNNING)
        async with self.runtime.session_factory() as db:
            claimed = await db.execute(
                update(Operation)
                .where(
                    Operation.id == op_id,
                    Operation.cancel_requested_at.is_(None),
                    Operation.status == OperationStatus.RUNNING.value,
                )
                .values(detail="switch")
            )
            if getattr(claimed, "rowcount", 0) != 1:
                await db.rollback()
                return "cancelled"
            op = await db.get(Operation, op_id)
            assert op is not None and op.stack_id is not None
            params = op.params or {}
            to_destination = UUID(params["to_destination_id"])
            # The stack's destination may have been changed by a request that raced this move's
            # own (both checked before either was visible): never overwrite it.
            link = await db.get(StackDestination, op.stack_id, with_for_update=True)
            if link is None or str(link.destination_id) != params.get("from_destination_id"):
                await db.rollback()
                await self._log(
                    op_id, "error", "the stack's destination was changed while the copies moved"
                )
                return await self._fail_step(op_id, "switch", "link_changed")
            new_ids = set(mapping.values())
            planned = {c["id"]: c for c in plan}
            twins: dict[UUID, BackupCopy] = {}
            # Rows of our own on the new repository that name these snapshots: leftovers of an
            # earlier move away from it that were not forgotten yet (restic copy then found
            # the snapshot there and skipped it). The moved copy owns the snapshot now.
            for row in await db.scalars(
                select(BackupCopy).where(
                    BackupCopy.repository_id == target,
                    (BackupCopy.data_snapshot_id.in_(new_ids))
                    | (BackupCopy.meta_snapshot_id.in_(new_ids)),
                )
            ):
                if row.origin_copy_id is not None and str(row.origin_copy_id) in planned:
                    # The same copy, made there while it was the stack's second destination.
                    twins[row.origin_copy_id] = row
                    continue
                if row.status not in LEFTOVER_STATES:
                    await db.rollback()
                    await self._log(
                        op_id, "error", "a copied snapshot already belongs to another copy"
                    )
                    return await self._fail_step(op_id, "switch", "snapshot_conflict")
                await db.delete(row)
            for unknown in await db.scalars(
                select(UnknownSnapshot).where(
                    UnknownSnapshot.repository_id == target,
                    UnknownSnapshot.snapshot_id.in_(new_ids),
                )
            ):
                await self.runtime.maintenance_alerts.unknown_copy_closed(
                    db, target, unknown.snapshot_id
                )
                await db.delete(unknown)
            await db.flush()
            copies = list(
                await db.scalars(
                    select(BackupCopy)
                    .where(BackupCopy.id.in_([UUID(i) for i in planned]))
                    .with_for_update()
                )
            )
            leftovers: list[BackupCopy] = []
            moved: dict[UUID, BackupCopy] = {}
            skipped = 0
            for copy in copies:
                want = planned[str(copy.id)]
                if (
                    copy.repository_id != source
                    or copy.status not in LIVE_COPY_STATES
                    or copy.data_snapshot_id != want["data"]
                ):
                    skipped += 1
                    continue
                twin = twins.get(copy.id)
                if twin is not None:  # one snapshot, one row: the moved copy takes its place
                    if twin.pinned and not copy.pinned:
                        copy.pinned, copy.pinned_at = True, twin.pinned_at
                        copy.pinned_by, copy.pin_note = twin.pinned_by, twin.pin_note
                    for model in (Restore, RestoreTest):
                        await db.execute(
                            update(model).where(model.copy_id == twin.id).values(copy_id=copy.id)
                        )
                    await db.delete(twin)
                    await db.flush()
                old_data, old_meta = copy.data_snapshot_id, copy.meta_snapshot_id
                copy.repository_id = target
                copy.data_snapshot_id = mapping[old_data]
                if old_meta and old_meta == want["meta"]:
                    copy.meta_snapshot_id = mapping[old_meta]
                elif old_meta:
                    # Written after the plan: not copied; stage 6 writes it again.
                    copy.meta_snapshot_id = None
                    copy.status = CopyStatus.META_PENDING.value
                moved[copy.id] = copy
                leftovers.append(
                    BackupCopy(
                        stack_id=copy.stack_id,
                        repository_id=source,
                        operation_id=None,
                        node_id=copy.node_id,
                        kind=copy.kind,
                        data_snapshot_id=old_data,
                        meta_snapshot_id=old_meta,
                        snapshot_time=copy.snapshot_time,
                        size_bytes=copy.size_bytes,
                        data_added_bytes=copy.data_added_bytes,
                        file_count=copy.file_count,
                        duration_s=copy.duration_s,
                        complete=copy.complete,
                        unreadable_count=copy.unreadable_count,
                        definition_only=copy.definition_only,
                        definition_version_id=copy.definition_version_id,
                        downtime_ms=copy.downtime_ms,
                        status=CopyStatus.FORGET_PENDING.value,
                        retention_time=copy.retention_time,
                        forget_requested_at=now,
                        forget_operation_id=op_id,
                        warnings=[MOVED],
                        created_at=copy.created_at,
                    )
                )
            await db.flush()
            db.add_all(leftovers)
            await swap_origins(db, target)
            # Restore plans not started yet follow their copy.
            for r in await db.scalars(
                select(Restore).where(
                    Restore.copy_id.in_(list(moved) or [UUID(int=0)]),
                    Restore.state.in_(
                        (
                            RestoreState.DRAFT.value,
                            RestoreState.CHECKING.value,
                            RestoreState.READY.value,
                        )
                    ),
                )
            ):
                follows = moved.get(r.copy_id) if r.copy_id is not None else None
                if follows is not None:
                    r.repository_id = follows.repository_id
                    r.data_snapshot_id = follows.data_snapshot_id
                    r.meta_snapshot_id = follows.meta_snapshot_id
            link.destination_id = to_destination
            op.result = {
                "mode": MODE_MOVE,
                "moved": len(moved),
                "not_moved": skipped,
                "snapshots": len(mapping),
            }
            done = f"copies_moved:{len(moved)}"
            await st.set_step(db, op_id, "switch", POSITION["switch"], StepState.DONE, done)
            await st.log_line(
                db,
                op_id,
                "info",
                f"{len(moved)} copies now live on the new destination; the stack backs up there",
            )
            await audit.record(
                db,
                action="stack.destination.moved",
                target=f"stack:{op.stack_id}",
                detail={
                    "operation": str(op_id),
                    "destination": str(to_destination),
                    "moved": len(moved),
                },
            )
            await db.commit()
        return None

    async def _cleanup(self, op_id: UUID, source: UUID) -> int:
        """Step 5: forget the old snapshot ids (stage 9 forget step, nothing chosen by
        retention), then prune. Returns the number of warnings."""
        await self._step(op_id, "cleanup", StepState.RUNNING)
        now = utcnow()
        prune: st.StepResult | None = None
        try:
            async with self.access.repository(source) as scmd:
                forget = await forgets.forget_repository(
                    self.runtime, source, scmd, now=now, only=set(), operation_id=op_id
                )
                ref = await forgets.target_ref(self.runtime, source)
                if forget.outcome == "done" and ref is not None:
                    prune = await prunes.prune_repository(
                        self.runtime, ref, scmd, now=now, timeout=PRUNE_TIMEOUT, operation_id=op_id
                    )
        except mr.AccessError as err:
            # The old destination cannot be used now: stage 9 forgets the leftovers later.
            forget = st.StepResult("not_run", err.code)
        cleanup: dict[str, Any] = {
            "forget": forget.outcome,
            "forget_reason": forget.reason,
            "prune": prune.outcome if prune else None,
            "prune_reason": prune.reason if prune else None,
        }
        warnings = 0
        if forget.outcome != "done":
            warnings += 1
            message = "old_copies_left"
        elif prune is None or prune.outcome != "done":
            warnings += 1
            message = "old_copies_forgotten"
        else:
            message = "old_copies_removed"
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            op.result = {**(op.result or {}), "cleanup": cleanup}
            await st.set_step(
                db,
                op_id,
                "cleanup",
                POSITION["cleanup"],
                StepState.DONE if forget.outcome == "done" else StepState.FAILED,
                message,
            )
            await db.commit()
        return warnings

    async def _undo_target(self, op_id: UUID, target: UUID) -> None:
        """Before the switch: forget, on the new repository, the snapshots of this plan that
        the catalog does not know (copied by this attempt). Their packs go at the next prune.
        A failure leaves them as unknown copies (stage 9 alerts once)."""
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            keys = set(((op.params or {}).get("keys") or {}).values()) if op else set()
            known = {
                i
                for data, meta in await db.execute(
                    select(BackupCopy.data_snapshot_id, BackupCopy.meta_snapshot_id).where(
                        BackupCopy.repository_id == target
                    )
                )
                for i in (data, meta)
                if i
            }
        if not keys:
            return
        try:
            async with self.access.repository(target) as tcmd:
                listing, problem = await forgets.list_snapshots(tcmd)
                if listing is None:
                    await self._log(
                        op_id, "warn", f"copies on the new destination not removed ({problem})"
                    )
                    return
                drop = sorted(
                    str(s.get("id"))
                    for s in listing.snapshots
                    if snapshot_key(s) in keys and str(s.get("id")) not in known
                )
                failed = 0
                for at in range(0, len(drop), FORGET_BATCH):
                    result = await st.run_with_unlock(
                        self.runtime,
                        tcmd,
                        st.repository_target(target),
                        "forget",
                        *drop[at : at + FORGET_BATCH],
                        timeout=mr.FORGET_TIMEOUT,
                        operation_id=op_id,
                    )
                    if result.code != 0 or result.timed_out:
                        failed += 1
        except mr.AccessError as err:
            await self._log(
                op_id, "warn", f"copies on the new destination not removed ({err.code})"
            )
            return
        if drop:
            await self._log(
                op_id,
                "warn" if failed else "info",
                f"{len(drop)} copied snapshots removed from the new destination"
                if not failed
                else "copied snapshots could not all be removed from the new destination",
            )

    async def _end(
        self,
        op_id: UUID,
        status: OperationStatus,
        reason: str | None,
        *,
        warnings: int = 0,
    ) -> None:
        now = utcnow()
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is None or op.status in FINAL:
                return
            await _close_steps(db, op_id, StepState.SKIPPED)
            op.status = status.value
            op.finished_at = now
            op.started_at = op.started_at or now
            op.failure_reason = reason
            op.warnings = warnings or None
            op.detail = None
            # The lock rows go with the final state: a stop before the release cannot leave
            # the two repositories held by a finished operation.
            await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op_id))
            await audit.record(
                db,
                action="stack.destination.change",
                outcome="success" if status == OperationStatus.SUCCEEDED else "failure",
                target=f"stack:{op.stack_id}",
                detail={"operation": str(op_id), "state": status.value, "reason": reason},
            )
            await db.commit()


async def _remove_unused_repository(db: AsyncSession, repository_id: UUID) -> None:
    """Delete a repository row that nothing uses: never initialised, no copy, no lock row, no
    operation and no open destination change of its stack (a concurrent request may have taken
    the same row as its target before it locks it). Row-locked first on PostgreSQL, as every
    repository lock taker does."""
    row = await db.scalar(
        select(Repository).where(Repository.id == repository_id).with_for_update()
    )
    if (
        row is None
        or row.restic_id is not None
        or LOCKS.has_writers(repository_id)
        or LOCKS.in_maintenance(repository_id)
        or await open_change(db, row.stack_id) is not None
    ):
        return
    for model, column in (
        (BackupCopy, BackupCopy.repository_id),
        (ResourceLock, ResourceLock.resource_id),
        (Operation, Operation.repository_id),
    ):
        used = await db.scalar(
            select(func.count()).select_from(model).where(column == repository_id)
        )
        if used:
            return
    await db.delete(row)
