"""The automatic restore test, central side (docs/dev/phase3-restore-test-design.md).

A test is one agent operation, ``restore.test``, with the life cycle of a restore's standalone
child (:class:`~ferryway_central.restores.children.ChildLifecycle`): the node, exclusive, the
repository, shared, and a ``read`` grant. The agent restores the items one at a time into
temporary volumes, counts them and removes the volumes; this service chooses the stack, compares
the counts with the copy's manifest, keeps the history (``restore_tests``) and raises or closes
the alert.

A test that never ran, or whose outcome is lost, says nothing about the copy: it ends ``not_run``
with no alert, and the automatic test tries again while the window lasts.
"""

import asyncio
import contextlib
import logging
import random
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts, audit, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    Node,
    NodeStatus,
    Operation,
    OperationStatus,
    Stack,
    StackStatus,
)
from ferryway_central.db.models_destinations import GrantMode, Repository
from ferryway_central.db.models_maintenance import MaintenancePass, PassState
from ferryway_central.db.models_operations import (
    BackupCopy,
    CopyKind,
    CopyStatus,
    OperationLog,
    OperationStep,
)
from ferryway_central.db.models_restoretest import RestoreTest, RestoreTestOutcome
from ferryway_central.destinations.grants import USABLE
from ferryway_central.maintenance import settings as ms
from ferryway_central.moves import service as moves
from ferryway_central.nodes import address
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restores.children import FINAL, ChildLifecycle
from ferryway_central.restores.model import TYPE_TEST
from ferryway_central.restoretest import settings as ts
from ferryway_central.restoretest.compare import Expected, differs, expected_items
from ferryway_central.runtime import Runtime
from ferryway_central.schedule.times import ScheduleTimes, next_run_after, runs_between
from ferryway_central.stacks.errors import StackError

log = logging.getLogger(__name__)

SWEEP_EVERY = timedelta(seconds=5)
START_WITHIN = timedelta(hours=24)
"""After the maintenance window opens. The window's own work comes first and may be long."""
RETRY_AFTER = timedelta(minutes=15)
"""Pause after an automatic test that did not run."""
LOST_AFTER = timedelta(hours=1)
"""An outcome still unknown after this, on a node whose journal does not hold the test."""
LOST_AT_LAST = timedelta(hours=25)
"""An outcome unknown for longer than a test may last: the node never came back."""
HISTORY = timedelta(days=180)
OPEN_PASS = (PassState.WAITING_FOR_ROUNDS.value, PassState.RUNNING.value)
RAN = (RestoreTestOutcome.PASSED.value, RestoreTestOutcome.FAILED.value)

NO_COPY = "no_testable_copy"
NODE_AWAY = "node_not_connected"
OUTDATED = "agent_outdated"
NO_STACK = "no_stack"
MOVING = "destination_change_running"
DIFFERENT = "different"
"""Failure: what was restored is not what the copy's manifest lists."""
FAILURES = frozenset(
    {
        DIFFERENT,
        "docker",
        "source_missing",
        "unsupported_path",
        "repository",
        "restic",
        "helper",
        "own_container",
        "state",
        "no_space",
        "timed_out",
    }
)
"""Reasons of ``failed`` (the agent's but the first); any other is ``failed``."""
AGENT_RESTARTED = "agent_restarted"
COPY_GONE = "copy_gone"
LOST = "outcome_lost"
NOT_RUN = frozenset(
    {
        NODE_AWAY,
        OUTDATED,
        AGENT_RESTARTED,
        COPY_GONE,
        LOST,
        "node_busy",
        "node_revoked",
        "repository_busy",
        "central_restarted",
    }
)
"""Reasons of ``not_run``; any other is ``not_started``."""
REASONS = FAILURES | NOT_RUN | {"failed", "not_started"}


@dataclass(frozen=True)
class Candidate:
    stack: Stack
    copy: BackupCopy
    copy_time: datetime
    node_id: UUID
    items: list[Expected]


def copy_time(copy: BackupCopy) -> datetime:
    return copy.retention_time or copy.snapshot_time or copy.created_at


def _one_of(known: frozenset[str], code: str | None, other: str) -> str:
    return code if code in known else other


class RestoreTestService(ChildLifecycle):
    child_types = frozenset({TYPE_TEST})

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.progress: dict[UUID, dict[str, Any]] = {}
        self._child_ids: set[UUID] = set()
        self._resynced: dict[UUID, UUID] = {}
        self._log_last: dict[UUID, int] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._last_purge: datetime | None = None
        self._closing = False

    # --- tasks ------------------------------------------------------------------------------

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        if self._closing:
            coro.close()  # the sweep of the next start resumes
            return asyncio.ensure_future(asyncio.sleep(0))

        async def guard() -> None:
            try:
                await coro
            except Exception:
                log.exception("restore test task failed")

        task = asyncio.ensure_future(guard())
        self._tasks.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            coro.close()  # never started when cancelled at once; else a no-op

        task.add_done_callback(done)
        return task

    async def close(self) -> None:
        self._closing = True
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=10.0)
        for task in list(self._tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def run(self, every: timedelta = SWEEP_EVERY) -> None:
        while not self._closing:
            await asyncio.sleep(every.total_seconds())
            # A task of its own: stopping the loop never cuts a transaction.
            await asyncio.wait({self.spawn(self.sweep())})

    async def recover(self) -> None:
        await self.recover_children()

    # --- the operation ----------------------------------------------------------------------

    def grant_mode(self, op: Operation) -> GrantMode | None:
        return GrantMode.READ

    async def child_accepted(self, op_id: UUID) -> None:
        async with self.runtime.session_factory() as db:
            test = await self._test_of(db, op_id)
            if test is not None and test.started_at is None:
                test.started_at = utcnow()
                await db.commit()

    def child_final(self, op_id: UUID, parent_id: UUID | None, restore_id: UUID | None) -> None:
        self.spawn(self._settle(op_id))

    async def build_frame(self, db: AsyncSession, op: Operation) -> pb.Operation | None:
        keys, params = self.runtime.keys, op.params or {}
        repo = await db.get(Repository, UUID(str(params["repository_id"])))
        if keys is None or repo is None:
            return None
        kinds = {
            "volume": pb.RESTORE_ITEM_KIND_VOLUME,
            "bind": pb.RESTORE_ITEM_KIND_BIND_TO_VOLUME,
        }
        frame = pb.Operation(operation_id=str(op.id), type=op.type)
        frame.restore_test.CopyFrom(
            pb.RestoreTestParams(
                repository=pb.RestoreRepository(
                    url="rest:"
                    + await address.repository_url(db, op.node_id, repo.destination_id, repo.id),
                    password=keys.repository_password(repo.id),
                ),
                snapshot_id=str(params["snapshot_id"]),
                items=[
                    pb.RestoreTestItem(
                        kind=kinds[i["kind"]], source=i["source"], expected_bytes=i["bytes"]
                    )
                    for i in params["items"]
                ],
            )
        )
        return frame

    # --- choice -----------------------------------------------------------------------------

    async def _last_copy(self, db: AsyncSession, stack_id: UUID) -> BackupCopy | None:
        """The latest copy with its data and manifest in place; hot and image copies are parts
        of a migration, not copies of the stack."""
        found: BackupCopy | None = await db.scalar(
            select(BackupCopy)
            .where(
                BackupCopy.stack_id == stack_id,
                BackupCopy.status == CopyStatus.OK.value,
                BackupCopy.kind != CopyKind.IMAGE.value,
                BackupCopy.hot.is_(False),
                BackupCopy.origin_copy_id.is_(None),  # not its copy on a second destination
            )
            .order_by(
                func.coalesce(
                    BackupCopy.retention_time, BackupCopy.snapshot_time, BackupCopy.created_at
                ).desc()
            )
            .limit(1)
        )
        return found

    async def _candidate(self, db: AsyncSession, stack: Stack) -> Candidate | str:
        """What a test of ``stack`` would do now, or why it cannot run."""
        copy = await self._last_copy(db, stack.id)
        items = expected_items(copy.manifest) if copy and not copy.definition_only else []
        repo = await db.get(Repository, copy.repository_id) if copy else None
        if copy is None or repo is None or not items or repo.status not in USABLE:
            return NO_COPY
        if await moves.open_change(db, stack.id) is not None:
            return MOVING  # the snapshot the test would read may be gone when it runs
        node_id = await settings_store.get(db, ts.NODE_ID) or stack.node_id
        node = await db.get(Node, node_id)
        if (
            node is None
            or node.deleted_at is not None
            or node.status != NodeStatus.ACTIVE.value
            or self.ready_conn(node_id) is None
        ):
            return NODE_AWAY
        if TYPE_TEST not in (node.agent_operation_types or []):
            return OUTDATED
        return Candidate(stack, copy, copy_time(copy), node_id, items)

    async def choose(self, db: AsyncSession) -> Candidate | str:
        """The testable stack tested longest ago, at random among equals; else why none is."""
        last: dict[UUID, datetime] = {
            stack_id: at
            for stack_id, at in (
                await db.execute(
                    select(RestoreTest.stack_id, func.max(RestoreTest.created_at))
                    .where(RestoreTest.outcome.in_(RAN))
                    .group_by(RestoreTest.stack_id)
                )
            ).all()
        }
        stacks = list(
            await db.scalars(
                select(Stack).where(
                    Stack.deleted_at.is_(None), Stack.status == StackStatus.PRESENT.value
                )
            )
        )
        random.shuffle(stacks)  # the sort is stable: equals stay in random order
        stacks.sort(key=lambda s: last[s.id].timestamp() if s.id in last else 0.0)
        reasons: set[str] = set()
        for stack in stacks:
            found = await self._candidate(db, stack)
            if isinstance(found, Candidate):
                return found
            reasons.add(found)
        for reason in (OUTDATED, NODE_AWAY, MOVING, NO_COPY):  # the one to act on first
            if reason in reasons:
                return reason
        return NO_STACK

    # --- when -------------------------------------------------------------------------------

    async def _window(self, db: AsyncSession) -> ScheduleTimes:
        window = await settings_store.get(db, ms.WINDOW)
        zone = await settings_store.get(db, settings_store.TIMEZONE)
        return ScheduleTimes.parse(window.at, [window.weekday], installation_time_zone=zone)

    async def _due_at(self, db: AsyncSession) -> datetime | None:
        """When the next automatic test is due (None: no automatic test yet, due now)."""
        last = await db.scalar(
            select(func.max(RestoreTest.created_at)).where(
                RestoreTest.requested_by == audit.SYSTEM,
                RestoreTest.outcome != RestoreTestOutcome.NOT_RUN.value,
            )
        )
        if last is None:
            return None
        days: int = await settings_store.get(db, ts.INTERVAL_DAYS)
        found: datetime = last + timedelta(days=days)
        return found

    async def next_at(self, db: AsyncSession, now: datetime) -> datetime | None:
        """The window opening the next automatic test starts from (None: switched off)."""
        if not await settings_store.get(db, ts.ENABLED):
            return None
        times = await self._window(db)
        due = await self._due_at(db)
        opened = runs_between(times, now - START_WITHIN, now)
        if opened and (due is None or due <= now):
            return opened[-1]
        return next_run_after(times, max(now, due) if due else now)

    async def _auto_due(self, db: AsyncSession, now: datetime) -> bool:
        if not await settings_store.get(db, ts.ENABLED) or self.runtime.keys is None:
            return False
        due = await self._due_at(db)
        if due is not None and due > now:
            return False
        if not runs_between(await self._window(db), now - START_WITHIN, now):
            return False
        blocked = await db.scalar(
            select(RestoreTest.id)
            .where(
                (RestoreTest.outcome == RestoreTestOutcome.OPEN.value)
                | (
                    (RestoreTest.requested_by == audit.SYSTEM)
                    & (RestoreTest.finished_at > now - RETRY_AFTER)
                )
            )
            .limit(1)
        )
        maintained = await db.scalar(
            select(MaintenancePass.id).where(MaintenancePass.state.in_(OPEN_PASS)).limit(1)
        )
        return (
            blocked is None
            and maintained is None
            and not await self.runtime.recovery_hold.held(db)  # stage 11: suspended
        )

    # --- start ------------------------------------------------------------------------------

    async def _start(
        self, db: AsyncSession, found: Candidate, requested_by: str, now: datetime
    ) -> RestoreTest:
        """Creates the test and its operation (commits); refused when one is open."""
        op = await self.create_child(
            db,
            type_=TYPE_TEST,
            node_id=found.node_id,
            stack_id=found.stack.id,
            restore_id=None,
            parent_id=None,
            requested_by=requested_by,
            params={
                "repository_id": str(found.copy.repository_id),
                "copy_id": str(found.copy.id),
                "snapshot_id": found.copy.data_snapshot_id,
                "items": [
                    {"kind": i.kind, "source": i.source, "bytes": i.bytes} for i in found.items
                ],
            },
            now=now,
        )
        test = RestoreTest(
            stack_id=found.stack.id,
            copy_id=found.copy.id,
            copy_time=found.copy_time,
            node_id=found.node_id,
            operation_id=op.id,
            requested_by=requested_by,
            outcome=RestoreTestOutcome.OPEN.value,
            created_at=now,
        )
        db.add(test)
        op_id = op.id
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise StackError("a restore test of this stack is open", code="test_open") from None
        self.kick_child(op_id)
        return test

    async def request(self, db: AsyncSession, stack: Stack, user_id: UUID) -> RestoreTest:
        """An administrator's "test now"; the caller's audit entry is committed with it."""
        found = await self._candidate(db, stack)
        if isinstance(found, str):
            raise StackError(
                {
                    NO_COPY: "this stack has no copy that can be tested",
                    NODE_AWAY: "the node of the test is not connected",
                    OUTDATED: "the agent of the node is too old for the restore test",
                    MOVING: "a destination change of this stack is in progress",
                }[found],
                code=found,
            )
        return await self._start(db, found, str(user_id), utcnow())

    # --- outcome ----------------------------------------------------------------------------

    async def _test_of(self, db: AsyncSession, op_id: UUID) -> RestoreTest | None:
        found: RestoreTest | None = await db.scalar(
            select(RestoreTest)
            .where(
                RestoreTest.operation_id == op_id,
                RestoreTest.outcome == RestoreTestOutcome.OPEN.value,
            )
            .with_for_update()
        )
        return found

    async def _judge(
        self, db: AsyncSession, op: Operation, test: RestoreTest
    ) -> tuple[RestoreTestOutcome, str | None]:
        result = op.result or {}
        if op.status == OperationStatus.CANCELLED.value:
            return RestoreTestOutcome.CANCELLED, None
        if not result.get("from_agent"):
            return RestoreTestOutcome.NOT_RUN, _one_of(NOT_RUN, op.failure_reason, "not_started")
        if str(result.get("detail") or "").startswith("interrupted"):
            return RestoreTestOutcome.NOT_RUN, AGENT_RESTARTED
        copy = await db.get(BackupCopy, test.copy_id) if test.copy_id else None
        if op.status != OperationStatus.SUCCEEDED.value:
            asked = op.params or {}
            if copy is not None and (str(copy.repository_id), copy.data_snapshot_id) != (
                asked.get("repository_id"),
                asked.get("snapshot_id"),
            ):  # moved to another destination before the test read it
                return RestoreTestOutcome.NOT_RUN, COPY_GONE
            return RestoreTestOutcome.FAILED, _one_of(FAILURES, op.failure_reason, "failed")
        restored = [i for i in result.get("items") or [] if isinstance(i, dict)]
        if copy is None:  # kept while the test is open: only a removed stack or destination
            return RestoreTestOutcome.NOT_RUN, COPY_GONE
        test.files = sum(int(i.get("regular_files") or 0) for i in restored)
        test.bytes = sum(int(i.get("regular_file_bytes") or 0) for i in restored)
        wrong = differs(expected_items(copy.manifest), restored)
        if wrong is not None:
            log.warning("restore test %s: %s is not what the copy lists", test.id, wrong)
            # Activity must not call it a success: the agent only restored and counted.
            op.status, op.failure_reason = OperationStatus.FAILED.value, DIFFERENT
            return RestoreTestOutcome.FAILED, DIFFERENT
        return RestoreTestOutcome.PASSED, None

    async def _settle(self, op_id: UUID) -> None:
        """The outcome of a test whose operation ended, once, with its alert."""
        async with self.runtime.session_factory() as db:
            test = await self._test_of(db, op_id)
            op = await db.get(Operation, op_id)
            if test is None or op is None or op.status not in FINAL:
                return
            outcome, reason = await self._judge(db, op, test)
            test.outcome, test.reason = outcome.value, reason
            test.finished_at = op.finished_at or utcnow()
            stack = await db.get(Stack, test.stack_id)
            if stack is not None and outcome == RestoreTestOutcome.FAILED:
                await alerts.restore_test_failed(db, stack, op.id, reason=reason)
            elif stack is not None and outcome == RestoreTestOutcome.PASSED:
                await alerts.restore_test_passed(db, stack.id)
            await db.commit()
        log.info("restore test of operation %s: %s", op_id, outcome.value)

    # --- sweep ------------------------------------------------------------------------------

    async def sweep(self, now: datetime | None = None) -> None:
        now = now or utcnow()
        async with read_session(self.runtime.session_factory) as db:
            tests = (
                await db.execute(
                    select(RestoreTest.operation_id, Operation.status)
                    .outerjoin(Operation, Operation.id == RestoreTest.operation_id)
                    .where(RestoreTest.outcome == RestoreTestOutcome.OPEN.value)
                )
            ).all()
        if tests:
            await self.sweep_children(now)
            await self._give_up_lost(now)
            for op_id, status in tests:
                if op_id is not None and status in FINAL:  # ended while the central stopped
                    await self._settle(op_id)
        await self._start_automatic(now)
        if self._last_purge is None or now - self._last_purge >= timedelta(days=1):
            self._last_purge = now
            await self.purge(now)

    async def _start_automatic(self, now: datetime) -> None:
        async with read_session(self.runtime.session_factory) as db:
            if not await self._auto_due(db, now):
                return
            if isinstance(await self.choose(db), str):
                return
        if await self.runtime.rounds_gate.busy():  # a round never waits for a test
            return
        async with self.runtime.session_factory() as db:
            found = await self.choose(db)
            if isinstance(found, Candidate):
                with contextlib.suppress(StackError):  # asked by hand meanwhile
                    await self._start(db, found, audit.SYSTEM, now)

    async def _give_up_lost(self, now: datetime) -> None:
        """Nothing waits on a test: one whose outcome is lost ends and gives the node back."""
        async with read_session(self.runtime.session_factory) as db:
            waiting = select(Operation.id).where(
                self._scope(),
                Operation.status == OperationStatus.UNKNOWN.value,
                Operation.unknown_since <= now - LOST_AFTER,
            )
            if await db.scalar(waiting.limit(1)) is None:
                return
        ended: list[UUID] = []
        async with self.runtime.session_factory() as db:
            for op in await db.scalars(
                select(Operation).where(Operation.id.in_(waiting)).with_for_update()
            ):
                assert op.unknown_since is not None
                absent = (op.params or {}).get("journal_absent_at")
                if absent or op.unknown_since <= now - LOST_AT_LAST:
                    await self.finalize_child(db, op, OperationStatus.FAILED, LOST, now)
                    ended.append(op.id)
            await db.commit()
        for op_id in ended:
            await self._settle(op_id)

    async def purge(self, now: datetime) -> None:
        """Operations of tests older than 180 days, as for every type; the tests stay."""
        async with self.runtime.session_factory() as db:
            old = list(
                await db.scalars(
                    select(Operation.id).where(
                        self._scope(),
                        Operation.status.in_(FINAL),
                        Operation.finished_at < now - HISTORY,
                    )
                )
            )
            if not old:
                return
            await db.execute(delete(OperationLog).where(OperationLog.operation_id.in_(old)))
            await db.execute(delete(OperationStep).where(OperationStep.operation_id.in_(old)))
            await db.execute(delete(Operation).where(Operation.id.in_(old)))
            await db.commit()


class OpenTestCopies:
    """``Runtime.copies_in_use`` (stage 9) plus the copies of open tests."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
        rows = await db.scalars(
            select(RestoreTest.copy_id)
            .join(BackupCopy, BackupCopy.id == RestoreTest.copy_id)
            .where(
                RestoreTest.outcome == RestoreTestOutcome.OPEN.value,
                BackupCopy.repository_id == repository_id,
            )
        )
        return set(await self.inner.open_copies(db, repository_id)) | {c for c in rows if c}
