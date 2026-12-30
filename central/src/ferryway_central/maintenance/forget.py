"""The forget step of one repository (stage 9 design, "Retention: the forget step").

Runs under the central's repository lock (:mod:`.locks`). Steps: unlock when a previous run
left a stale lock, list every snapshot, reconcile the listing with the catalog, plan, guard,
forget by explicit ids, list again. The catalog decides: restic never applies a policy
(``--keep-*`` is never passed) and ``forget`` never runs with ``--prune``.

Reconcile, for each listed snapshot, in this order:

1. data or metadata id of a live copy: known;
2. an id of a copy ``forget_pending`` or ``forgotten``: a leftover of our own, forgotten again;
3. and 4. handed to the stage 6 orphan adoption (a finished backup's data snapshot with no copy
   is recorded; the central's metadata write of a ``meta_pending`` copy is its own; the first
   pass of a finished backup, read with the stack running, is a leftover and is forgotten);
5. anything else: unknown (stored once, alert once; never counted, never deleted by itself).

Then: an unknown row no longer listed gets ``gone_at`` (its alert closes); a ``missing`` copy
whose data snapshot is listed again is live again (``ok``, or ``meta_pending`` without its
metadata snapshot); a live copy whose data snapshot is gone becomes ``missing`` (the
repository is "to verify", alert ``copy_missing``); a copy whose metadata snapshot alone is
gone gets ``meta_missing`` and goes back to ``meta_pending`` so stage 6 writes it again; a
``forget_pending`` copy whose ids are all gone becomes ``forgotten``.

Forgetting is restartable: the chosen copies become ``forget_pending`` and are committed before
restic runs; ``forget`` gets only ids of the listing taken under the same lock (restic 0.20.0
removes nothing when one id is missing, check M1), at most 100 per call; a fresh listing then
decides which copies are ``forgotten``. A crash in between leaves ``forget_pending`` copies that
the next run completes.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select

from ferryway_central.db.models import Operation
from ferryway_central.db.models_destinations import (
    Destination,
    Repository,
    RepositoryStatus,
    StackDestination,
)
from ferryway_central.db.models_maintenance import UnknownSnapshot
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy, CopyStatus
from ferryway_central.db.models_seconds import StackSecondDestination
from ferryway_central.maintenance import plan as plans
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance import unknown as unknowns
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

FORGET_BATCH = 100
LEFTOVER_STATES = (CopyStatus.FORGET_PENDING.value, CopyStatus.FORGOTTEN.value)


@dataclass
class Listing:
    snapshots: list[dict[str, Any]]

    @property
    def ids(self) -> set[str]:
        return {str(s.get("id", "")) for s in self.snapshots}


async def list_snapshots(cmd: mr.Command) -> tuple[Listing | None, str | None]:
    """Every snapshot, all hosts and tags (``--no-lock``: the central holds the repository)."""
    result = await mr.run(cmd, "snapshots", "--json", "--no-lock", timeout=mr.LIST_TIMEOUT)
    if result.timed_out:
        return None, "timeout"
    if result.code == mr.EXIT_MISSING:
        return None, "repository_missing"
    if result.code == mr.EXIT_WRONG_PASSWORD:
        return None, "password_mismatch"
    if result.code != 0:
        return None, "unreachable"
    snapshots = mr.snapshots_of(result)
    if snapshots is None:
        return None, "unreachable"
    return Listing(snapshots), None


async def target_ref(runtime: Runtime, repository_id: UUID) -> TargetRef | None:
    from ferryway_central.db.models import Stack

    async with runtime.session_factory() as db:
        repo = await db.get(Repository, repository_id)
        if repo is None:
            return None
        destination = await db.get(Destination, repo.destination_id)
        stack = await db.get(Stack, repo.stack_id)
    return TargetRef(
        target=st.repository_target(repository_id),
        destination_id=repo.destination_id,
        destination_name=destination.name if destination else "",
        repository_id=repository_id,
        stack_id=repo.stack_id,
        stack_name=stack.name if stack else None,
    )


def _ids(copy: BackupCopy) -> list[str]:
    return [i for i in (copy.data_snapshot_id, copy.meta_snapshot_id) if i]


async def forget_repository(
    runtime: Runtime,
    repository_id: UUID,
    cmd: mr.Command,
    *,
    now: datetime,
    only: set[UUID] | None = None,
    unknown_ids: set[str] | None = None,
    operation_id: UUID | None = None,
    everything: bool = False,
) -> st.StepResult:
    """The forget step (see the module doc). ``only``: a delete by hand of these copies (the
    plan only refuses protected ones). ``unknown_ids``: unknown snapshots an administrator
    deletes. ``everything``: the copies a destination change left on a repository that is not
    the stack's current one (owner decision of 15 Dec): every copy is forgotten, also the ones
    retention protects there; pinned copies, copies a restore uses and copies whose metadata is
    still being written are refused, and ``missing`` copies (not listed under the lock) become
    ``forgotten``. Refused as a whole (``current_destination``) when the repository is the
    stack's current one again. The result detail holds counts and copy ids, never a path or
    restic text."""
    target = st.repository_target(repository_id)
    ref = await target_ref(runtime, repository_id)
    if ref is None:
        return st.StepResult("not_run", "not_found")

    # 1. Unlock when a previous command was stopped.
    async with runtime.session_factory() as db:
        check_state = await st.check_state(
            db, target, destination_id=ref.destination_id, repository_id=repository_id
        )
        needs_unlock = check_state.unlock_needed
        await db.commit()
    if needs_unlock and await st.unlock(runtime, cmd, target, operation_id, reason="interrupted"):
        async with runtime.session_factory() as db:
            state_row = await st.check_state(db, target, destination_id=ref.destination_id)
            state_row.unlock_needed = False
            await db.commit()

    # 2. List.
    listing, problem = await list_snapshots(cmd)
    if listing is None:
        return st.StepResult("not_run", problem)
    listed = {str(s.get("id", "")): s for s in listing.snapshots}

    # Clock guard and catalog view (nothing written yet).
    async with runtime.session_factory() as db:
        all_copies = list(
            await db.scalars(select(BackupCopy).where(BackupCopy.repository_id == repository_id))
        )
        live = [c for c in all_copies if c.status in LIVE_COPY_STATES]
        await plans.fill_retention_times(db, live)
        behind = plans.clock_behind(live, now)
        live_ids = {i for c in live for i in _ids(c)}
        # A missing copy listed again is ours: it comes back below, never through adoption.
        missing_ids = {
            i for c in all_copies if c.status == CopyStatus.MISSING.value for i in _ids(c)
        }
        leftover_ids = {i for c in all_copies if c.status in LEFTOVER_STATES for i in _ids(c)}
        await db.rollback()
    if behind:
        return st.StepResult("not_run", "clock_behind")

    # 3. Reconcile: candidates go through the stage 6 adoption first (outside our session).
    unknown_snaps: dict[str, dict[str, Any]] = {}
    leftovers: set[str] = set()
    for snapshot_id, snap in listed.items():
        if snapshot_id in live_ids or snapshot_id in missing_ids:
            continue
        if snapshot_id in leftover_ids:
            leftovers.add(snapshot_id)
            continue
        verdict = "unknown"
        if runtime.backups is not None:
            verdict = await runtime.backups.adopt_orphan(repository_id, snap, now)
        if verdict == "hot":
            leftovers.add(snapshot_id)
        elif verdict == "unknown":
            unknown_snaps[snapshot_id] = snap

    alerts_hook = runtime.maintenance_alerts
    detail: dict[str, Any] = {}
    async with runtime.session_factory() as db:
        # Row locks (PostgreSQL): a pin or delete by hand committed meanwhile is seen, and one
        # that comes later waits for this plan and then finds the copy no longer live.
        copies = list(
            await db.scalars(
                select(BackupCopy)
                .where(BackupCopy.repository_id == repository_id)
                .with_for_update()
            )
        )
        missing: list[BackupCopy] = []
        found_again = 0
        leftovers_cleared = 0
        for copy in copies:
            if copy.status == CopyStatus.MISSING.value and copy.data_snapshot_id in listed:
                # An earlier listing was wrong or empty: the copy is live again. The repository
                # stays "to verify" until a check passes.
                found_again += 1
                if copy.meta_snapshot_id and copy.meta_snapshot_id in listed:
                    copy.status = CopyStatus.OK.value
                else:
                    if copy.meta_snapshot_id:
                        copy.warnings = sorted({*(copy.warnings or []), plans.META_MISSING})
                    copy.meta_snapshot_id = None
                    copy.status = CopyStatus.META_PENDING.value
            elif copy.status in LIVE_COPY_STATES:
                if copy.data_snapshot_id not in listed:
                    copy.status = CopyStatus.MISSING.value
                    missing.append(copy)
                elif copy.meta_snapshot_id and copy.meta_snapshot_id not in listed:
                    copy.warnings = sorted({*(copy.warnings or []), plans.META_MISSING})
                    copy.meta_snapshot_id = None
                    copy.status = CopyStatus.META_PENDING.value
            elif copy.status == CopyStatus.FORGET_PENDING.value and not any(
                i in listed for i in _ids(copy)
            ):
                # Chosen by an earlier run that stopped after its forget: gone already.
                copy.status = CopyStatus.FORGOTTEN.value
                copy.forgotten_at = now
                leftovers_cleared += 1
        for snap in unknown_snaps.values():
            row, new = await unknowns.record(db, repository_id, snap, now)
            if new:
                await alerts_hook.unknown_copy(db, ref, row.snapshot_id)
        for row in await unknowns.mark_gone(db, repository_id, unknown_snaps, now):
            await alerts_hook.unknown_copy_closed(db, repository_id, row.snapshot_id)
        if missing:
            repo = await db.get(Repository, repository_id)
            if repo is not None and repo.status == RepositoryStatus.READY.value:
                repo.status = RepositoryStatus.CHECK_FAILED.value
            await alerts_hook.integrity_check_failed(
                db,
                ref,
                reason="copy_missing",
                num_errors=len(missing),
                operation_id=operation_id,
            )
            await st.log_line(
                db, operation_id, "error", f"{len(missing)} copies are missing from the repository"
            )
        if found_again:
            await st.log_line(
                db, operation_id, "info", f"{found_again} missing copies are listed again"
            )

        # 4. Plan.
        live = [c for c in copies if c.status in LIVE_COPY_STATES]
        await plans.fill_retention_times(db, live)
        stack_id = ref.stack_id
        assert stack_id is not None
        policy, source = await plans.stack_policy(db, stack_id)
        tz = await plans.installation_zone(db)
        in_use = await runtime.copies_in_use.open_copies(db, repository_id)
        ctx = await plans.migration_context(db, stack_id)
        view = plans.build_plan(
            live,
            policy,
            now=now,
            tz=tz,
            in_use=in_use,
            pending=ctx.pending,
            image_refs=ctx.image_refs,
            regular=ctx.regular,
        )
        for copy_id, reasons in view.reasons.items():
            copy = view.copies[copy_id]
            copy.retention_reasons = reasons
            copy.retention_at = now
        refused: dict[str, str] = {}
        chosen: list[BackupCopy] = []
        stop: str | None = None
        cleared_missing = 0
        if everything:
            # Checked under the lock: a change back to this destination since the request
            # makes these the stack's current copies, never removed by this action; so does
            # choosing it as the second destination.
            links = (
                await db.get(StackDestination, stack_id),
                await db.get(StackSecondDestination, stack_id),
            )
            if any(x is not None and x.destination_id == ref.destination_id for x in links):
                stop = "current_destination"
            else:
                for copy in sorted(live, key=lambda c: str(c.id)):
                    if copy.pinned:
                        refused[str(copy.id)] = "copy_pinned"
                    elif copy.id in view.in_use:
                        refused[str(copy.id)] = "copy_in_use"
                    elif copy.status != CopyStatus.OK.value:
                        refused[str(copy.id)] = "copy_meta_pending"
                    else:
                        chosen.append(copy)
                for copy in copies:
                    if copy.status == CopyStatus.MISSING.value:
                        # Not in the listing taken under the lock: nothing left to forget.
                        copy.status = CopyStatus.FORGOTTEN.value
                        copy.forgotten_at = now
                        copy.forget_operation_id = operation_id
                        cleared_missing += 1
        elif unknown_ids is not None and only is None:
            pass  # a delete of unknown snapshots forgets only them (and our own leftovers)
        elif only is not None:
            for copy_id in sorted(only):
                wanted = view.copies.get(copy_id)
                if wanted is None:
                    refused[str(copy_id)] = "copy_gone"
                    continue
                reason = plans.protected_reason(view, wanted)
                if reason is None and wanted.status != CopyStatus.OK.value:
                    reason = "copy_meta_pending"  # Resolved 8
                if reason is not None:
                    refused[str(copy_id)] = reason
                    continue
                chosen.append(wanted)
        else:
            chosen = [view.copies[c] for c in view.forget]

        # 5. and 6. Mark, then forget.
        for copy in chosen:
            copy.status = CopyStatus.FORGET_PENDING.value
            copy.forget_requested_at = now
            copy.forget_operation_id = operation_id
        removable_unknown: set[str] = set()
        if unknown_ids:
            for row in await db.scalars(
                select(UnknownSnapshot).where(
                    UnknownSnapshot.repository_id == repository_id,
                    UnknownSnapshot.snapshot_id.in_(unknown_ids),
                )
            ):
                if row.snapshot_id in unknown_snaps:
                    removable_unknown.add(row.snapshot_id)
        await st.log_line(
            db,
            operation_id,
            "info",
            f"plan ({source} policy): {len(view.plan.keep)} kept, {len(chosen)} to forget, "
            f"{len(view.deferred)} deferred",
        )
        detail = {
            "policy_source": source,
            "kept": len(view.plan.keep),
            "deferred": len(view.deferred),
            "missing": len(missing),
            "found_again": found_again,
            "unknown": len(unknown_snaps),
        }
        if refused:
            detail["refused"] = refused
        if cleared_missing:
            detail["missing_cleared"] = cleared_missing
        if everything and leftovers_cleared:
            detail["leftovers_cleared"] = leftovers_cleared
        chosen_ids = [c.id for c in chosen]
        await db.commit()
    if stop is not None:
        return st.StepResult("refused", stop, detail)

    to_forget = sorted(
        {i for c in chosen for i in _ids(c) if i in listed} | leftovers | removable_unknown
    )
    failed_calls = 0
    for start in range(0, len(to_forget), FORGET_BATCH):
        batch = to_forget[start : start + FORGET_BATCH]
        result = await st.run_with_unlock(
            runtime,
            cmd,
            target,
            "forget",
            *batch,
            timeout=mr.FORGET_TIMEOUT,
            operation_id=operation_id,
        )
        if result.code != 0 or result.timed_out:
            failed_calls += 1
            log.warning(
                "forget on repository %s failed: %s",
                repository_id,
                mr.safe_line(result, cmd.hidden),
            )

    removed_by = None
    if removable_unknown and operation_id is not None:
        async with runtime.session_factory() as db:
            requester = await db.scalar(
                select(Operation.requested_by).where(Operation.id == operation_id)
            )
        removed_by = requester
    forgotten: list[str] = []
    listing_problem: str | None = None
    if to_forget:
        after, problem = await list_snapshots(cmd)
        if after is None:
            listing_problem = problem or "unreachable"
        if after is not None:
            remaining = after.ids
            async with runtime.session_factory() as db:
                for copy in await db.scalars(
                    select(BackupCopy).where(
                        BackupCopy.repository_id == repository_id,
                        BackupCopy.status == CopyStatus.FORGET_PENDING.value,
                    )
                ):
                    if not any(i in remaining for i in _ids(copy)):
                        copy.status = CopyStatus.FORGOTTEN.value
                        copy.forgotten_at = now
                        forgotten.append(str(copy.id))
                for row in await db.scalars(
                    select(UnknownSnapshot).where(
                        UnknownSnapshot.repository_id == repository_id,
                        UnknownSnapshot.snapshot_id.in_(removable_unknown or {""}),
                    )
                ):
                    if row.snapshot_id not in remaining:
                        was_open = unknowns.is_open(row)
                        row.removed_at = now
                        row.removed_by = removed_by
                        if was_open:
                            await alerts_hook.unknown_copy_closed(
                                db, repository_id, row.snapshot_id
                            )
                await db.commit()
    async with runtime.session_factory() as db:
        state_row = await st.check_state(db, target, destination_id=ref.destination_id)
        state_row.last_forget_at = now
        await st.log_line(db, operation_id, "info", f"{len(forgotten)} copies forgotten")
        await db.commit()
    detail.update(
        {
            "forgotten": len(forgotten),
            "forgotten_ids": forgotten[:500],
            "chosen_ids": [str(c) for c in chosen_ids][:500],
            "failed_calls": failed_calls,
        }
    )
    await st.audit_system(
        runtime,
        "maintenance.forget",
        target,
        {
            "stack": str(ref.stack_id),
            "operation": str(operation_id) if operation_id else None,
            "kept": detail["kept"],
            "forgotten": len(forgotten),
            "deferred": detail["deferred"],
            "missing": detail["missing"],
            "unknown": detail["unknown"],
        },
        ok=failed_calls == 0,
    )
    # A run that settled nothing but refusals is refused; one that also cleared missing copies
    # or an earlier run's leftovers is done, with the refusals as a warning.
    settled = chosen_ids or (everything and (cleared_missing or leftovers or leftovers_cleared))
    if (only is not None or everything) and refused and not settled:
        return st.StepResult("refused", next(iter(refused.values())), detail)
    if failed_calls:
        return st.StepResult("failed", "forget_failed", detail)
    if everything and listing_problem is not None:
        # The copies chosen stay "chosen for removal" and nothing says whether they went: the
        # deletion did not finish (a new request finishes it), and nothing is pruned.
        return st.StepResult("failed", listing_problem, detail)
    return st.StepResult("done", None, detail)
