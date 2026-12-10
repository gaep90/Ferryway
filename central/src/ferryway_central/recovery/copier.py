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

State lives in the setting ``catalog.state`` (not exported). Successful copies write no audit
entry, failures do (``catalog.copy``, outcome ``failure``).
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
from sqlalchemy.orm import Mapper

from ferryway_central import audit, clock, settings_store
from ferryway_central.db.models import AuditEntry, Outcome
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
)

CATALOG_STATE = SettingDef[dict[str, Any]]("catalog.state", dict[str, Any], {})
"""``{"last_attempt_at", "last_success_at", "last_reason", "targets": {key: {"label", "ok",
"at", "snapshot_id", "digest", "error"}}}``; no secret."""


def snapshot_tags(revision: str) -> list[str]:
    return [TAG, f"fw-format={catalog_format.FORMAT_VERSION}", f"fw-schema={revision}"]


def newest_first(snapshots: Sequence[Snapshot]) -> list[Snapshot]:
    return sorted(snapshots, key=lambda s: (s.time, s.id), reverse=True)


def to_forget(snapshots: Sequence[Snapshot], keep: int = KEEP) -> list[str]:
    """Ids of the catalog snapshots beyond the ``keep`` newest."""
    return [s.id for s in newest_first(snapshots)[keep:]]


async def write_catalog(restic: Restic, data: bytes, revision: str, *, keep: int = KEEP) -> str:
    """Store one catalog version (creating the repository if needed), then keep the newest
    ``keep``. Returns the new snapshot id."""
    try:
        await restic.snapshots(TAG)
    except RepositoryNotFoundError:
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

    def as_state(self, at: str, digest: str | None) -> dict[str, Any]:
        return {
            "label": self.label,
            "ok": self.ok,
            "at": at,
            "snapshot_id": self.snapshot_id,
            "digest": digest if self.ok else None,
            "error": self.error,
        }


def _error_code(err: Exception) -> str:
    if isinstance(err, ResticError):
        return {10: "catalog_not_found", 11: "repository_locked", 12: "master_key_wrong"}.get(
            err.exit_code or -1, "destination_unreachable"
        )
    return getattr(err, "code", "catalog_copy_failed")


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
        self._wake = asyncio.Event()
        self._due: float | None = None
        self._first_change: float | None = None
        self._reason = ""
        self._closed = False
        _listeners.add(self._on_change)

    # --- triggers ------------------------------------------------------------------------

    def _on_change(self, _action: str) -> None:
        self.notify_config_change()

    def _schedule(self, due: float, reason: str) -> None:
        if self._due is None or due < self._due:
            self._due = due
            self._reason = reason
        self._wake.set()

    def notify_config_change(self) -> None:
        """A configuration change: copy a few minutes after the last one."""
        now = time.monotonic()
        if self._first_change is None:
            self._first_change = now
        due = min(now + self._change_delay, self._first_change + self._change_max_delay)
        self._due = due  # a later change moves the copy, up to the cap
        self._reason = "config_change"
        self._wake.set()

    def notify_round_finished(self) -> None:
        """A round ended (scheduler, stage 8): copy now."""
        self._schedule(time.monotonic(), "round")

    @property
    def pending(self) -> bool:
        return self._due is not None

    # --- loop ----------------------------------------------------------------------------

    async def run(self) -> None:
        """Background task: waits for the next due copy and writes it."""
        while not self._closed:
            timeout = None if self._due is None else max(0.0, self._due - time.monotonic())
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout)
            if self._due is None or time.monotonic() < self._due:
                continue
            reason = self._reason
            self._due = self._first_change = None
            try:
                results = await self.copy_now(reason)
            except Exception:
                log.exception("catalog copy failed")
                results = [TargetResult("", "", ok=False)]
            if any(not r.ok for r in results):
                self._schedule(time.monotonic() + self._retry_delay, "retry")

    async def close(self) -> None:
        self._closed = True
        _listeners.discard(self._on_change)
        self._wake.set()

    # --- copy ----------------------------------------------------------------------------

    async def copy_now(self, reason: str = "manual") -> list[TargetResult]:
        """Write the catalog to every target now. Returns one result per target (empty when
        the central has no key yet or no destination)."""
        runtime = self._runtime
        async with self._lock:
            keys = runtime.keys
            if keys is None or not runtime.setup_completed:
                return []
            async with runtime.session_factory() as session:
                targets = await locations.catalog_targets(session, keys)
            if not targets:
                log.info("catalog copy (%s): no destination to write to", reason)
                return []
            try:
                catalog = await catalog_format.read_catalog(runtime.engine)
            except catalog_format.CatalogError as err:
                log.error("catalog copy (%s): the database cannot be exported: %s", reason, err)
                async with runtime.session_factory() as session:
                    state = await settings_store.get(session, CATALOG_STATE)
                failed = [
                    TargetResult(t.key, t.label, ok=False, error=str(err), code=err.code)
                    for t in targets
                ]
                await self._save(state, failed, None, reason)
                return failed
            data = catalog_format.encode(catalog)
            digest = catalog_format.content_digest(catalog, keys.catalog)
            async with runtime.session_factory() as session:
                state = await settings_store.get(session, CATALOG_STATE)
            known = state.get("targets", {}) if isinstance(state.get("targets"), dict) else {}
            results: list[TargetResult] = []
            for target in targets:
                previous = known.get(target.key) or {}
                if previous.get("ok") and previous.get("digest") == digest:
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
                results.append(await self._write(target, data, catalog.schema_revision, keys))
            await self._save(state, results, digest, reason)
            return results

    async def _write(
        self, target: locations.CatalogTarget, data: bytes, revision: str, keys: KeySet
    ) -> TargetResult:
        restic = Restic(target.location, keys.catalog_password(), binary=self._binary)
        try:
            snapshot_id = await write_catalog(restic, data, revision, keep=self._keep)
        except ResticError as err:
            log.warning("catalog copy to %s failed: %s", target.label, err)
            return TargetResult(
                target.key, target.label, ok=False, error=str(err), code=_error_code(err)
            )
        log.info("catalog copy written to %s (snapshot %s)", target.label, snapshot_id[:8])
        return TargetResult(target.key, target.label, ok=True, snapshot_id=snapshot_id)

    async def _save(
        self, state: dict[str, Any], results: list[TargetResult], digest: str | None, reason: str
    ) -> None:
        now = clock.utcnow().isoformat()
        targets = dict(state.get("targets") or {})
        for result in results:
            if result.skipped:
                continue
            targets[result.key] = result.as_state(now, digest)
        new_state = {
            **state,
            "last_attempt_at": now,
            "last_reason": reason,
            "targets": targets,
        }
        if results and all(r.ok for r in results):
            new_state["last_success_at"] = now
        async with self._runtime.session_factory() as session:
            await settings_store.set_value(session, CATALOG_STATE, new_state)
            for result in results:
                if not result.ok:
                    await audit.record(
                        session,
                        action="catalog.copy",
                        outcome=Outcome.FAILURE,
                        target=f"destination:{result.key}",
                        detail={"reason": result.code or "catalog_copy_failed"},
                    )
            await session.commit()
        # TODO(stage 7): alert hook "catalog copy failed" for failed targets.
