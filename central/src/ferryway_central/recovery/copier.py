"""Catalog copy: an encrypted copy of the central's database in a dedicated restic repository
on every destination (``<root>/catalog``), the last :data:`KEEP` versions kept.

Each copy is one snapshot made with ``restic backup --stdin`` of the JSON document of
:mod:`ferryway_central.recovery.catalog_format`, host :data:`HOST`, tags :data:`TAG`,
``fw-format=<n>`` and ``fw-schema=<revision>``. The password is the catalog key (HKDF label
``ferryway/v1/catalog``, base64url). Readers list the tagged snapshots and pick the newest by
time themselves; retention forgets explicit ids (never a policy) and prunes.

Triggers: :meth:`CatalogCopier.notify_round_finished` (copy now; called by the scheduler),
:meth:`CatalogCopier.notify_config_change` (copy :data:`CHANGE_DELAY` after the last change, at
most :data:`CHANGE_MAX_DELAY` after the first pending one) and :meth:`CatalogCopier.copy_now`.
Configuration changes are noticed from the audit log: every successful entry whose action is
not in :data:`NOT_CONFIG_PREFIXES` (and is not a ``*.test``) counts. A failed copy is retried
after :data:`RETRY_DELAY`. An identical catalog (same keyed digest) is not written again to a
target that already holds it.

A target that already holds a catalog copy is never re-created automatically: if its catalog
repository disappears (an unmounted folder, a replaced bucket) the copy fails with
``catalog_not_found`` instead of starting a new repository somewhere unexpected. An admin can
ask for a new one on that target (``copy_now(recreate=<key>)``). A target whose location
changed since its last successful copy starts a new repository.

While the central is held after a restore from the catalog (:mod:`.hold`) no copy is written:
the old central may still write and prune the same catalog repository. Due copies are dropped;
the confirmation that the old central is off asks for one at once (:meth:`notify_round_finished`)
and "copy now" is refused meanwhile.

State lives in the setting ``catalog.state`` (not exported). Successful copies write no audit
entry; a failure does (``catalog.copy``, outcome ``failure``) when the target was not already
failing with the same reason, so a lasting failure is recorded once, not every retry.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper

from ferryway_central import alerts, audit, clock, settings_store
from ferryway_central.db.models import AuditEntry, Outcome
from ferryway_central.notify import service as notify_service
from ferryway_central.notify.events import EventId
from ferryway_central.recovery import catalog_format, locations
from ferryway_central.recovery.restic import (
    RepositoryNotFoundError,
    Restic,
    ResticError,
    Snapshot,
)
from ferryway_central.security.keys import KeySet
from ferryway_central.settings_store import SettingDef

if TYPE_CHECKING:
    from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

KEEP = 30
HOST = "ferryway-central"
TAG = "ferryway-catalog"
CHANGE_DELAY = timedelta(minutes=5)
CHANGE_MAX_DELAY = timedelta(minutes=30)
RETRY_DELAY = timedelta(minutes=15)

NOT_CONFIG_PREFIXES = (
    "auth.",
    "audit.",
    "setup.",
    "definition.",
    "inventory.",
    "maintenance.",
    "catalog.",
    "recovery.",
    "alert.",  # closing an alert by hand (stage 7); channel changes (alert_channel.*) count
    "alerts.",  # alert purge
    "schedule_run.",
    "portainer_backup.run",
    "portainer_backup.failed",
)

CATALOG_STATE = SettingDef[dict[str, Any]]("catalog.state", dict[str, Any], {})
"""``{"last_attempt_at", "last_success_at", "last_reason", "last_error", "targets": {key:
{"label", "location", "ok", "at", "last_success_at", "snapshot_id", "digest", "error",
"code"}}}``: ``at`` is the last attempt, ``snapshot_id``/``digest``/``last_success_at`` the last
successful copy; no secret."""


def snapshot_tags(revision: str) -> list[str]:
    return [TAG, f"fw-format={catalog_format.FORMAT_VERSION}", f"fw-schema={revision}"]


def newest_first(snapshots: Sequence[Snapshot]) -> list[Snapshot]:
    return sorted(snapshots, key=lambda s: (s.time, s.id), reverse=True)


def to_forget(snapshots: Sequence[Snapshot], keep: int = KEEP) -> list[str]:
    """Ids of the catalog snapshots beyond the ``keep`` newest."""
    return [s.id for s in newest_first(snapshots)[keep:]]


async def write_catalog(
    restic: Restic, data: bytes, revision: str, *, keep: int = KEEP, create: bool = True
) -> str:
    """Store one catalog version, then keep the newest ``keep``. Returns the new snapshot id.
    A missing repository is created only when ``create``; otherwise the
    :class:`RepositoryNotFoundError` is raised."""
    try:
        await restic.snapshots(TAG)
    except RepositoryNotFoundError:
        if not create:
            raise
        await restic.init()
    snapshot_id = await restic.backup_stdin(
        data, filename=catalog_format.FILENAME, host=HOST, tags=snapshot_tags(revision)
    )
    old = to_forget(await restic.snapshots(TAG), keep)
    if old:
        await restic.forget(old)
        await restic.prune()
    return snapshot_id


def is_config_change(action: str, outcome: str) -> bool:
    return (
        outcome == Outcome.SUCCESS.value
        and not action.startswith(NOT_CONFIG_PREFIXES)
        and not action.endswith(".test")
    )


_listeners: set[Callable[[str], None]] = set()


@event.listens_for(AuditEntry, "after_insert")
def _on_audit_entry(_mapper: Mapper[Any], _conn: Connection, entry: AuditEntry) -> None:
    if _listeners and is_config_change(entry.action, entry.outcome):
        for listener in list(_listeners):
            listener(entry.action)


@dataclass(frozen=True)
class TargetResult:
    key: str
    label: str
    ok: bool
    skipped: bool = False
    snapshot_id: str | None = None
    error: str | None = None
    code: str | None = None

    def as_state(
        self, at: str, digest: str | None, location: str | None, previous: dict[str, Any]
    ) -> dict[str, Any]:
        """The target's new state; a failure keeps the last successful copy's fields, its
        location included (``location`` is where the last successful copy is)."""
        if self.ok:
            return {
                "label": self.label,
                "location": location,
                "ok": True,
                "at": at,
                "last_success_at": at,
                "snapshot_id": self.snapshot_id,
                "digest": digest,
                "error": None,
                "code": None,
            }
        return {
            "label": self.label,
            "location": previous.get("location"),
            "ok": False,
            "at": at,
            "last_success_at": previous.get("last_success_at"),
            "snapshot_id": previous.get("snapshot_id"),
            "digest": None,
            "error": self.error,
            "code": self.code,
        }


GENERIC_FAILURE = "the catalog copy failed; the central's log has the details"


def _error_code(err: Exception) -> str:
    if isinstance(err, ResticError):
        return {10: "catalog_not_found", 11: "repository_locked", 12: "master_key_wrong"}.get(
            err.exit_code or -1, "destination_unreachable"
        )
    return getattr(err, "code", "catalog_copy_failed")


def _targets_state(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    targets = state.get("targets")
    return dict(targets) if isinstance(targets, dict) else {}


class CatalogCopier:
    """Writes catalog copies for a running central (see the module docstring)."""

    def __init__(
        self,
        runtime: "Runtime",
        *,
        restic_binary: str | None = None,
        keep: int = KEEP,
        change_delay: timedelta = CHANGE_DELAY,
        change_max_delay: timedelta = CHANGE_MAX_DELAY,
        retry_delay: timedelta = RETRY_DELAY,
    ) -> None:
        self._runtime = runtime
        self._binary = restic_binary
        self._keep = keep
        self._change_delay = change_delay.total_seconds()
        self._change_max_delay = change_max_delay.total_seconds()
        self._retry_delay = retry_delay.total_seconds()
        self._lock = asyncio.Lock()
        self._target_locks: dict[str, asyncio.Lock] = {}
        self._wake = asyncio.Event()
        # Two deadlines: the debounced configuration change (moves later with every change,
        # up to the cap) and the next round or retry (only ever earlier). The copy runs at
        # the earlier of the two.
        self._change_due: float | None = None
        self._first_change: float | None = None
        self._soon_due: float | None = None
        self._soon_reason = ""
        self._closed = False
        _listeners.add(self._on_change)

    # --- triggers ------------------------------------------------------------------------

    def _on_change(self, _action: str) -> None:
        self.notify_config_change()

    @property
    def _due(self) -> float | None:
        dues = [d for d in (self._change_due, self._soon_due) if d is not None]
        return min(dues) if dues else None

    def _schedule(self, due: float, reason: str) -> None:
        if self._soon_due is None or due < self._soon_due:
            self._soon_due = due
            self._soon_reason = reason
        self._wake.set()

    def notify_config_change(self) -> None:
        """A configuration change: copy a few minutes after the last one."""
        now = time.monotonic()
        if self._first_change is None:
            self._first_change = now
        # A later change moves this copy, up to the cap; it never delays a round or a retry.
        cap = self._first_change + self._change_max_delay
        self._change_due = min(now + self._change_delay, cap)
        self._wake.set()

    def notify_round_finished(self) -> None:
        """A round ended (scheduler, stage 8): copy now."""
        self._schedule(time.monotonic(), "round")

    @property
    def pending(self) -> bool:
        return self._due is not None

    def target_lock(self, key: str) -> asyncio.Lock:
        """The lock of one catalog target, shared with the stage 9 integrity check of that
        catalog repository (a check never overlaps a copy, nor the prune that follows it)."""
        return self._target_locks.setdefault(key, asyncio.Lock())

    # --- loop ----------------------------------------------------------------------------

    async def run(self) -> None:
        """Background task: waits for the next due copy and writes it."""
        while not self._closed:
            due = self._due
            timeout = None if due is None else max(0.0, due - time.monotonic())
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout)
            due = self._due
            if due is None or time.monotonic() < due:
                continue
            reason = (
                self._soon_reason
                if self._soon_due is not None and self._soon_due <= due
                else "config_change"
            )
            self._change_due = self._first_change = self._soon_due = None
            try:
                held = await self.held()
            except Exception:
                log.exception("the recovery hold could not be read: catalog copy retried later")
                self._schedule(time.monotonic() + self._retry_delay, "retry")
                continue
            if held:
                log.info("catalog copy (%s) not written: held after a recovery", reason)
                continue
            try:
                results = await self.copy_now(reason)
            except Exception:
                log.exception("catalog copy failed")
                results = [TargetResult("", "", ok=False)]
            if any(not r.ok for r in results):
                self._schedule(time.monotonic() + self._retry_delay, "retry")

    async def held(self) -> bool:
        """True while the recovery hold lasts (no copy is written)."""
        runtime = self._runtime
        if runtime.keys is None or not runtime.setup_completed:
            return False
        async with runtime.session_factory() as session:
            held = await runtime.recovery_hold.held(session)
            await session.commit()
        return held

    async def close(self) -> None:
        self._closed = True
        _listeners.discard(self._on_change)
        self._wake.set()

    # --- copy ----------------------------------------------------------------------------

    async def copy_now(
        self, reason: str = "manual", *, recreate: str | None = None
    ) -> list[TargetResult]:
        """Write the catalog to every target now. Returns one result per target (empty when
        the central has no key yet or no destination). Never raises: an unexpected error is
        logged, audited and returned as one failed result without a key. ``recreate`` is the
        key of one target whose catalog repository disappeared: only that one may start a new
        repository."""
        runtime = self._runtime
        async with self._lock:
            keys = runtime.keys
            if keys is None or not runtime.setup_completed:
                return []
            try:
                return await self._copy(keys, reason, recreate)
            except Exception:
                log.exception("catalog copy (%s) failed", reason)
                failed = TargetResult(
                    "", "", ok=False, error=GENERIC_FAILURE, code="catalog_copy_failed"
                )
                await self._save_safely({}, [failed], None, reason, {})
                return [failed]

    async def _copy(self, keys: KeySet, reason: str, recreate: str | None) -> list[TargetResult]:
        runtime = self._runtime
        async with runtime.session_factory() as session:
            targets = await locations.catalog_targets(session, keys)
        if not targets:
            log.info("catalog copy (%s): no destination to write to", reason)
            await self._close_removed_targets()
            return []
        async with runtime.session_factory() as session:
            state = await settings_store.get(session, CATALOG_STATE)
        where = {t.key: t.location.label for t in targets if t.location is not None}
        try:
            catalog = await catalog_format.read_catalog(runtime.engine)
        except Exception as err:
            if isinstance(err, catalog_format.CatalogError):
                log.error("catalog copy (%s): the database cannot be exported: %s", reason, err)
                message, code = str(err), err.code
            else:
                log.exception("catalog copy (%s): the database cannot be exported", reason)
                message, code = "the database cannot be exported", "catalog_export_failed"
            failed = [
                TargetResult(t.key, t.label, ok=False, error=message, code=code) for t in targets
            ]
            await self._save_safely(state, failed, None, reason, where)
            return failed
        data = catalog_format.encode(catalog)
        digest = catalog_format.content_digest(catalog, keys.catalog)
        known = _targets_state(state)
        results: list[TargetResult] = []
        for target in targets:
            previous = known.get(target.key) or {}
            if target.location is None:
                problem = target.error
                results.append(
                    TargetResult(
                        target.key,
                        target.label,
                        ok=False,
                        error=str(problem) if problem else "the destination cannot be used",
                        code=problem.code if problem else "destination_invalid",
                    )
                )
                continue
            same_place = previous.get("location") == target.location.label
            if same_place and previous.get("ok") and previous.get("digest") == digest:
                results.append(
                    TargetResult(
                        target.key,
                        target.label,
                        ok=True,
                        skipped=True,
                        snapshot_id=previous.get("snapshot_id"),
                    )
                )
                continue
            # Never written here before (or moved, or the admin asked): a new repository may be
            # created. Otherwise a missing repository is an error, not a fresh start.
            create = recreate == target.key or not (same_place and previous.get("last_success_at"))
            results.append(await self._write(target, data, catalog.schema_revision, keys, create))
        await self._save_safely(state, results, digest, reason, where)
        return results

    async def _write(
        self,
        target: locations.CatalogTarget,
        data: bytes,
        revision: str,
        keys: KeySet,
        create: bool,
    ) -> TargetResult:
        assert target.location is not None
        restic = Restic(target.location, keys.catalog_password(), binary=self._binary)
        try:
            async with self.target_lock(target.key):
                snapshot_id = await write_catalog(
                    restic, data, revision, keep=self._keep, create=create
                )
        except RepositoryNotFoundError as err:
            log.warning(
                "catalog copy to %s failed: its catalog repository is missing although a copy "
                "was written there before; no new one is created (is the destination mounted?)",
                target.label,
            )
            return TargetResult(
                target.key,
                target.label,
                ok=False,
                error="the catalog repository is missing at this destination",
                code=_error_code(err),
            )
        except ResticError as err:
            log.warning("catalog copy to %s failed: %s", target.label, err)
            return TargetResult(
                target.key, target.label, ok=False, error=str(err), code=_error_code(err)
            )
        log.info("catalog copy written to %s (snapshot %s)", target.label, snapshot_id[:8])
        return TargetResult(target.key, target.label, ok=True, snapshot_id=snapshot_id)

    async def _save_safely(
        self,
        state: dict[str, Any],
        results: list[TargetResult],
        digest: str | None,
        reason: str,
        where: dict[str, str],
    ) -> None:
        try:
            await self._save(state, results, digest, reason, where)
        except Exception:
            log.exception("the catalog copy state could not be saved")

    async def _save(
        self,
        state: dict[str, Any],
        results: list[TargetResult],
        digest: str | None,
        reason: str,
        where: dict[str, str],
    ) -> None:
        now = clock.utcnow().isoformat()
        async with self._runtime.session_factory() as session:
            if not state:  # re-read: the caller may not have it (unexpected failure)
                state = await settings_store.get(session, CATALOG_STATE)
            targets = _targets_state(state)
            to_audit: list[TargetResult] = []
            for result in results:
                if result.skipped:
                    continue
                if not result.ok:
                    before = targets.get(result.key) if result.key else state.get("last_error")
                    if not (
                        isinstance(before, dict)
                        and before.get("ok") is False
                        and before.get("code") == result.code
                    ):
                        to_audit.append(result)
                if result.key:
                    previous = targets.get(result.key) or {}
                    targets[result.key] = result.as_state(
                        now, digest, where.get(result.key), previous
                    )
            general = next((r for r in results if not r.key and not r.ok), None)
            new_state = {
                **state,
                "last_attempt_at": now,
                "last_reason": reason,
                "last_error": {"ok": False, "code": general.code} if general else None,
                "targets": targets,
            }
            if results and all(r.ok for r in results):
                new_state["last_success_at"] = now
            await settings_store.set_value(session, CATALOG_STATE, new_state)
            for result in to_audit:
                await audit.record(
                    session,
                    action="catalog.copy",
                    outcome=Outcome.FAILURE,
                    target=f"destination:{result.key}" if result.key else "catalog",
                    detail={"reason": result.code or "catalog_copy_failed"},
                )
            try:
                async with session.begin_nested():  # an alert never costs the state above
                    await self._alerts(session, results)
            except Exception as err:
                log.error("could not record the catalog copy alerts (%s)", type(err).__name__)
            await session.commit()

    async def _close_removed_targets(self) -> None:
        """No destination is left to write to: the alerts of the removed ones are closed."""
        try:
            async with self._runtime.session_factory() as session:
                await _close_removed(session, set())
                await session.commit()
        except Exception as err:
            log.error("could not close the catalog copy alerts (%s)", type(err).__name__)

    @staticmethod
    async def _alerts(session: AsyncSession, results: list[TargetResult]) -> None:
        """Stage 7: a failed target opens (or counts again) its "catalog copy failed" alert, a
        written one closes it. A round in which the export itself failed has one general
        result; a round that reached the targets closes that general alert. A round that
        listed its targets closes, as "no longer monitored", the alerts of destinations that
        are no longer targets (deleted, or no longer of a kind that holds the catalog)."""
        if any(r.key for r in results):
            await _close_removed(session, {r.key for r in results if r.key})
        tried = [r for r in results if not r.skipped]
        for result in tried:
            if result.ok:
                await alerts.catalog_copy_written(session, result.key)
            else:
                await alerts.catalog_copy_failed(
                    session,
                    result.key,
                    result.label or None,
                    result.code or "catalog_copy_failed",
                )
        if tried and all(r.key for r in tried):
            await alerts.catalog_copy_written(session, "")


async def _close_removed(session: AsyncSession, current: set[str]) -> None:
    """Close the "catalog copy failed" alerts of targets not in ``current`` (target keys).
    The general ``catalog`` alert (export failed) is left to the next round."""
    keep = {alerts.catalog_key(key) for key in current}
    for key in await notify_service.open_keys(session, EventId.CATALOG_COPY_FAILED):
        if key.startswith("catalog:") and key not in keep:
            await notify_service.close_alert(session, EventId.CATALOG_COPY_FAILED, key, gone=True)
