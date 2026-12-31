"""Feeds the second destinations (``copy.second`` operations, run by the central).

A sweep looks every minute for a stack with a copy that its second destination lacks and copies
the missing ones, one stack at a time. It never starts while a round runs: the network belongs to
the backups, so the stops do not grow. The main repository is held SHARED (backups and restores go
on), the second one alone, through the maintenance lock. Nothing is resumed after a restart: the
next sweep plans again, and ``restic copy`` skips what is already there."""

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ferryway_central import alerts
from ferryway_central.backup import locks as op_locks
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus, Stack
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.db.models_destinations import (
    Destination,
    Repository,
    StackDestination,
)
from ferryway_central.db.models_operations import (
    BackupCopy,
    CopyKind,
    CopyStatus,
    LockMode,
    LockResource,
    OperationStep,
    ResourceLock,
    StepState,
)
from ferryway_central.db.models_seconds import StackSecondDestination
from ferryway_central.destinations import repositories
from ferryway_central.maintenance import check as checks
from ferryway_central.maintenance import forget as forgets
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance.locks import BusyError, hold
from ferryway_central.moves import service as moves
from ferryway_central.notify.events import EventId
from ferryway_central.runtime import Runtime
from ferryway_central.schedule.members import scheduled_destinations

log = logging.getLogger(__name__)

TYPE_SECOND = "copy.second"
STEPS = (("prepare", 1), ("copy", 2), ("verify", 3))
POSITION = dict(STEPS)
SWEEP_EVERY = timedelta(minutes=1)
BATCH = 10
"""Copies per round of copy, verify and record: a cut loses at most one of them."""
RETRY = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=6))
BUSY_AGAIN = timedelta(minutes=5)
BUSY = "repository_busy"
LATE = timedelta(hours=24)
"""A copy missing there for longer raises the alert."""

REASONS = frozenset(
    {
        "copy_failed",
        "copy_timeout",
        "destination_disabled",
        "destination_unavailable",
        "internal_error",
        "interrupted",
        "mapping_incomplete",
        "repository_busy",
        "source_missing",
        "source_password_mismatch",
        "source_snapshot_missing",
        "source_unreachable",
        "target_init_failed",
        "target_mismatch",
        "target_missing",
        "target_password_mismatch",
        "target_unreachable",
        "verify_failed",
    }
)
"""Every reason a second copy or its alert may give (the interface has a text for each)."""


def retry_after(failures: int) -> timedelta:
    return RETRY[min(max(failures, 1), len(RETRY)) - 1]


async def missing_copies(
    db: AsyncSession, source_id: UUID, target_id: UUID | None
) -> list[BackupCopy]:
    """Copies of the main repository the second one never had, newest first. One that retention
    removed there is not copied again; one lost there (``missing``) is, and so is one removed
    before the destination was chosen (its old copies deleted, then chosen again)."""
    there = aliased(BackupCopy)
    has = there.status != CopyStatus.MISSING.value
    chosen_at = target_id and await db.scalar(
        select(StackSecondDestination.created_at)
        .join(
            Repository,
            (Repository.stack_id == StackSecondDestination.stack_id)
            & (Repository.destination_id == StackSecondDestination.destination_id),
        )
        .where(Repository.id == target_id)
    )
    if chosen_at is not None:
        removed_at = func.coalesce(there.forget_requested_at, there.forgotten_at, chosen_at)
        has &= (there.status != CopyStatus.FORGOTTEN.value) | (removed_at >= chosen_at)
    query = select(BackupCopy).where(
        BackupCopy.repository_id == source_id,
        BackupCopy.status == CopyStatus.OK.value,
        BackupCopy.hot.is_(False),
        BackupCopy.kind != CopyKind.IMAGE.value,
        BackupCopy.origin_copy_id.is_(None),
    )
    if target_id is not None:
        query = query.where(
            ~select(there.id)
            .where(
                there.repository_id == target_id,
                there.origin_copy_id == BackupCopy.id,
                has,
            )
            .exists()
        )
    query = query.order_by(BackupCopy.created_at.desc(), BackupCopy.id.desc())
    return list(await db.scalars(query))


async def sources(
    db: AsyncSession, stack_id: UUID, second_id: UUID, *, usable: bool = False
) -> list[Repository]:
    """Where the backups of the stack are made: its main destination, and those its schedules
    send it to. ``usable``: only the repositories that can be read now."""
    main = await db.get(StackDestination, stack_id)
    if main is None:
        return []
    others = sorted(await scheduled_destinations(db, stack_id) - {main.destination_id, second_id})
    found = []
    for destination_id in (main.destination_id, *others):
        repo = await moves.repository_of(db, stack_id, destination_id)
        if repo is None or repo.destination_id == second_id:
            continue
        if usable and (repo.restic_id is None or repo.status in moves.NOT_SOURCE):
            continue
        found.append(repo)
    return found


def second_row(origin: BackupCopy, repository_id: UUID, data: str, meta: str | None) -> BackupCopy:
    """The catalog row of ``origin``'s copy in the second repository. The pin applies to both
    places; retention decides there by itself."""
    same = (
        "stack_id", "node_id", "kind", "snapshot_time", "size_bytes", "file_count", "complete",
        "unreadable_count", "definition_version_id", "manifest", "retention_time", "pinned",
        "pinned_at", "pinned_by", "pin_note", "restore_id", "definition_only", "migration_id",
        "created_at",
    )  # fmt: skip
    return BackupCopy(
        **{name: getattr(origin, name) for name in same},
        repository_id=repository_id,
        origin_copy_id=origin.id,
        data_snapshot_id=data,
        meta_snapshot_id=meta,
        status=CopyStatus.OK.value,
    )


class SecondCopyService:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self._closing = False
        self._job: asyncio.Task[None] | None = None
        self._op_id: UUID | None = None
        self._cancelled: set[UUID] = set()
        self._ending: UUID | None = None

    @property
    def access(self) -> mr.ResticAccess:
        return self.runtime.maintenance_access or mr.DestinationAccess(self.runtime)

    # --- lifecycle --------------------------------------------------------------------------

    async def recover(self) -> int:
        """Startup: what was open was cut; its locks go and the sweep plans again."""
        async with self.runtime.session_factory() as db:
            ops = select(Operation.id).where(Operation.type == TYPE_SECOND)
            await db.execute(delete(ResourceLock).where(ResourceLock.operation_id.in_(ops)))
            cut = list(
                await db.scalars(
                    select(Operation).where(
                        Operation.type == TYPE_SECOND, Operation.status.in_(moves.OPEN)
                    )
                )
            )
            for op in cut:
                await self._close(db, op, OperationStatus.FAILED, "interrupted")
            await db.commit()
        return len(cut)

    async def run(self, every: timedelta = SWEEP_EVERY) -> None:
        while not self._closing:
            await asyncio.sleep(every.total_seconds())
            try:
                await self.sweep()
            except Exception:
                log.exception("the second destinations could not be swept")

    async def close(self) -> None:
        self._closing = True
        if self._job is not None:
            self._job.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._job

    async def cancel(self, op_id: UUID) -> bool:
        if self._op_id != op_id or self._job is None or self._job.done():
            return False
        if op_id in self._cancelled:
            return True
        if op_id == self._ending:  # cut there, the operation and its lock would stay
            return False
        self._cancelled.add(op_id)
        self._job.cancel()
        return True

    async def wait(self) -> None:
        if self._job is not None:
            await asyncio.wait({self._job})

    # --- choice -----------------------------------------------------------------------------

    async def sweep(self, now: datetime | None = None) -> UUID | None:
        """Start the next copy, if any; the operation's id."""
        now = now or utcnow()
        await self.check_late(now)
        if self._closing or (self._job is not None and not self._job.done()):
            return None
        if await self.runtime.rounds_gate.busy():
            return None
        async with self.runtime.session_factory() as db:
            if await self.runtime.recovery_hold.held(db):
                return None
            links = list(
                await db.scalars(
                    select(StackSecondDestination)
                    .join(Stack, Stack.id == StackSecondDestination.stack_id)
                    .where(Stack.deleted_at.is_(None))
                    .where(
                        (StackSecondDestination.next_try_at.is_(None))
                        | (StackSecondDestination.next_try_at <= now)
                    )
                    .order_by(
                        func.coalesce(
                            StackSecondDestination.last_success_at,
                            StackSecondDestination.created_at,
                        )
                    )
                )
            )
            ready = [link for link in links if await self._due(db, link)]
        for link in ready:
            return await self._start(link.stack_id, link.destination_id, now)
        return None

    async def check_late(self, now: datetime) -> None:
        """Raise or close the alert of each stack with a second destination; close those of the
        stacks that no longer have one."""
        async with self.runtime.session_factory() as db:
            if await self.runtime.recovery_hold.held(db):
                return
            linked: set[UUID] = set()
            for link, stack, dest in list(
                await db.execute(
                    select(StackSecondDestination, Stack, Destination)
                    .join(Stack, Stack.id == StackSecondDestination.stack_id)
                    .join(Destination, Destination.id == StackSecondDestination.destination_id)
                    .where(Stack.deleted_at.is_(None))
                )
            ):
                linked.add(stack.id)
                made = await sources(db, stack.id, dest.id)
                if not made:
                    continue
                target = await moves.repository_of(db, stack.id, dest.id)
                missing = [
                    copy
                    for source in made
                    for copy in await missing_copies(db, source.id, target.id if target else None)
                ]
                if not missing:
                    await alerts.second_copy_done(db, stack.id)
                    continue
                since = max(min(c.created_at for c in missing), link.created_at)
                if now - since >= LATE:
                    reason = link.last_reason if dest.enabled else "destination_disabled"
                    await alerts.second_copy_failed(db, stack, dest.name, reason)
            for stack_id in await db.scalars(
                select(Alert.stack_id).where(
                    Alert.event == EventId.SECOND_COPY_FAILED.value,
                    Alert.status == AlertStatus.OPEN.value,
                    Alert.stack_id.is_not(None),
                )
            ):
                if stack_id is not None and stack_id not in linked:
                    await alerts.second_copy_done(db, stack_id)
            await db.commit()

    async def _due(self, db: AsyncSession, link: StackSecondDestination) -> bool:
        dest = await db.get(Destination, link.destination_id)
        if dest is None or not dest.enabled or await moves.open_change(db, link.stack_id):
            return False
        return await self._source(db, link) is not None

    @staticmethod
    async def _source(db: AsyncSession, link: StackSecondDestination) -> Repository | None:
        """The first repository with copies that the second destination lacks: one operation
        copies from one repository, the next sweep takes the next."""
        target = await moves.repository_of(db, link.stack_id, link.destination_id)
        for source in await sources(db, link.stack_id, link.destination_id, usable=True):
            if await missing_copies(db, source.id, target.id if target else None):
                return source
        return None

    async def _start(self, stack_id: UUID, destination_id: UUID, now: datetime) -> UUID | None:
        target = await repositories.repository_row(self.runtime, stack_id, destination_id)
        async with self.runtime.session_factory() as db:
            link = await db.get(StackSecondDestination, stack_id, with_for_update=True)
            if link is None or link.destination_id != destination_id:
                return None  # changed meanwhile
            source = await self._source(db, link)
            if source is None:
                return None
            op = Operation(
                type=TYPE_SECOND,
                node_id=None,
                stack_id=stack_id,
                status=OperationStatus.PENDING.value,
                requested_by="system",
                params={
                    "source_repository_id": str(source.id),
                    "target_repository_id": str(target.id),
                    "to_destination_id": str(destination_id),
                },
                deadline_at=now + moves.DEADLINE,
                repository_id=source.id,
                created_at=now,
            )
            db.add(op)
            await db.flush()
            for name, position in STEPS:
                await st.set_step(db, op.id, name, position, StepState.PENDING)
            op_id, source_id = op.id, source.id
            taken = await op_locks.try_acquire(
                db, op_id, [(LockResource.REPOSITORY, source_id, LockMode.SHARED)]
            )
            if not taken:  # maintenance: nothing to tell, the next sweep tries again
                await db.rollback()
                await self._later(stack_id, now + BUSY_AGAIN)
                return None
            await db.commit()
        self._op_id = op_id
        self._job = asyncio.create_task(self._run(op_id, stack_id, source_id, target.id))
        return op_id

    async def _later(self, stack_id: UUID, at: datetime) -> None:
        async with self.runtime.session_factory() as db:
            await db.execute(
                update(StackSecondDestination)
                .where(StackSecondDestination.stack_id == stack_id)
                .values(next_try_at=at)
            )
            await db.commit()

    # --- the run ----------------------------------------------------------------------------

    async def _run(self, op_id: UUID, stack_id: UUID, source: UUID, target: UUID) -> None:
        reason: str | None
        try:
            async with hold(self.runtime, target, op_id, on_taken=self._running(op_id)):
                reason = await self._copy_all(op_id, source, target)
        except BusyError:
            reason = BUSY
        except asyncio.CancelledError:
            if op_id not in self._cancelled:
                raise  # shutdown: recover() closes it
            reason = "cancelled"
        except mr.AccessError as err:
            await self._log(op_id, "error", f"a destination cannot be used now ({err.code})")
            reason = "destination_unavailable"
        except Exception:
            log.exception("second copy %s failed", op_id)
            reason = "internal_error"
        self._ending = op_id
        await self._end(op_id, stack_id, reason)

    @staticmethod
    def _running(op_id: UUID) -> Any:
        async def mark(db: AsyncSession) -> None:
            await db.execute(
                update(Operation)
                .where(Operation.id == op_id)
                .values(status=OperationStatus.RUNNING.value, started_at=utcnow())
            )

        return mark

    async def _copy_all(self, op_id: UUID, source: UUID, target: UUID) -> str | None:
        """A failure code, or None when nothing is missing any more."""
        await self._step(op_id, "prepare", StepState.RUNNING)
        mover = moves.DestinationChangeService(self.runtime)
        problem = await mover.prepare_target(op_id, source, target)
        if problem is not None:
            return await self._fail(op_id, "prepare", problem)
        async with self.runtime.session_factory() as db:
            wanted = [c.id for c in await missing_copies(db, source, target)]
        await self._step(op_id, "prepare", StepState.DONE, f"copies_to_copy:{len(wanted)}")
        await self._step(op_id, "copy", StepState.RUNNING)
        done = 0
        for at in range(0, len(wanted), BATCH):
            count, problem = await self._batch(op_id, source, target, wanted[at : at + BATCH])
            done += count
            if problem is not None:
                return await self._fail(op_id, "copy", problem)
        await self._step(op_id, "copy", StepState.DONE, f"copies_copied:{done}")

        await self._step(op_id, "verify", StepState.RUNNING)
        async with self.access.repository(target) as cmd:
            result = await st.run_with_unlock(
                self.runtime,
                cmd,
                st.repository_target(target),
                "check",
                "--json",
                timeout=moves.VERIFY_TIMEOUT,
                operation_id=op_id,
            )
            verdict = checks.classify(result, cmd.hidden)
        if verdict.outcome.value != "passed":
            await self._log(op_id, "error", f"check of the second repository: {verdict.reason}")
            if verdict.reason in ("check_errors", "check_aborted"):
                await repositories.record_check(
                    self.runtime, target, False, f"second copy: {verdict.reason}"
                )
            return await self._fail(op_id, "verify", "verify_failed")
        await self._step(op_id, "verify", StepState.DONE)
        return None

    async def _batch(
        self, op_id: UUID, source: UUID, target: UUID, wanted: list[UUID]
    ) -> tuple[int, str | None]:
        """Copy, find each snapshot again in the second repository, record the rows."""
        async with self.runtime.session_factory() as db:
            rows = await db.scalars(
                select(BackupCopy).where(
                    BackupCopy.id.in_(wanted), BackupCopy.status == CopyStatus.OK.value
                )
            )  # one that retention removed meanwhile is left out
            plan = [(c.id, c.data_snapshot_id, c.meta_snapshot_id) for c in rows]
        ids = [i for _, data, meta in plan for i in (data, meta) if i]
        if not ids:
            return 0, None
        async with self.access.repository(source) as cmd:
            listing, problem = await forgets.list_snapshots(cmd)
        if listing is None:
            return 0, moves.side_reason("source", problem)
        snaps = {str(s.get("id", "")): s for s in listing.snapshots}
        if any(i not in snaps for i in ids):
            return 0, "source_snapshot_missing"
        async with self.access.pair(source, target) as pair:
            result = await st.run_with_unlock(
                self.runtime,
                pair,
                st.repository_target(target),
                "copy",
                *ids,
                timeout=moves.COPY_TIMEOUT,
                operation_id=op_id,
            )
            if result.code != 0 or result.timed_out:
                await self._log(op_id, "error", "copy: " + mr.safe_line(result, pair.hidden))
                return 0, "copy_timeout" if result.timed_out else "copy_failed"
        async with self.access.repository(target) as cmd:
            after, problem = await forgets.list_snapshots(cmd)
        if after is None:
            return 0, moves.side_reason("target", problem)
        mapping, lost = moves.build_mapping(snaps, after.snapshots, ids)
        async with self.runtime.session_factory() as db:
            count = 0
            for copy_id, data, meta in plan:
                if data not in mapping or (meta and meta not in mapping):
                    continue
                origin = await db.get(BackupCopy, copy_id)
                if origin is None:
                    continue
                # A row of the same snapshot that was lost or removed there and is back.
                await db.execute(
                    delete(BackupCopy).where(
                        BackupCopy.repository_id == target,
                        BackupCopy.origin_copy_id == copy_id,
                        BackupCopy.status.in_(
                            (CopyStatus.MISSING.value, CopyStatus.FORGOTTEN.value)
                        ),
                    )
                )
                db.add(second_row(origin, target, mapping[data], mapping[meta] if meta else None))
                count += 1
            await db.commit()
        return count, "mapping_incomplete" if lost else None

    # --- the end ----------------------------------------------------------------------------

    async def _end(self, op_id: UUID, stack_id: UUID, reason: str | None) -> None:
        now = utcnow()
        state = OperationStatus.FAILED
        if reason is None:
            state = OperationStatus.SUCCEEDED
        elif reason == "cancelled":
            state = OperationStatus.CANCELLED
        elif reason == BUSY:
            state = OperationStatus.SKIPPED
        async with self.runtime.session_factory() as db:
            op = await db.get(Operation, op_id)
            if op is not None:
                await self._close(db, op, state, None if reason == "cancelled" else reason)
            await db.execute(delete(ResourceLock).where(ResourceLock.operation_id == op_id))
            link = await db.get(StackSecondDestination, stack_id)
            if link is not None:
                if reason is None:
                    link.last_success_at, link.failures = now, 0
                    link.last_reason = link.next_try_at = None
                elif reason == BUSY:
                    link.next_try_at = now + BUSY_AGAIN
                elif reason == "cancelled":
                    link.next_try_at = now + RETRY[-1]
                else:
                    link.failures += 1
                    link.last_failure_at, link.last_reason = now, reason
                    link.next_try_at = now + retry_after(link.failures)
            await db.commit()
        self._cancelled.discard(op_id)

    @staticmethod
    async def _close(
        db: AsyncSession, op: Operation, state: OperationStatus, reason: str | None
    ) -> None:
        now = utcnow()
        await db.execute(
            update(OperationStep)
            .where(
                OperationStep.operation_id == op.id,
                OperationStep.state.in_((StepState.PENDING.value, StepState.RUNNING.value)),
            )
            .values(state=StepState.SKIPPED.value)
        )
        op.status, op.failure_reason = state.value, reason
        op.started_at = op.started_at or now
        op.finished_at = now

    async def _step(
        self, op_id: UUID, name: str, state: StepState, message: str | None = None
    ) -> None:
        async with self.runtime.session_factory() as db:
            await st.set_step(db, op_id, name, POSITION[name], state, message)
            await db.commit()

    async def _fail(self, op_id: UUID, name: str, reason: str) -> str:
        await self._step(op_id, name, StepState.FAILED, reason)
        return reason

    async def _log(self, op_id: UUID, level: str, text: str) -> None:
        async with self.runtime.session_factory() as db:
            await st.log_line(db, op_id, level, text)
            await db.commit()
