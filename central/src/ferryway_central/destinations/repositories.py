"""Repositories: creation by the central and its maintenance primitives.

The central always reaches a repository as ``restic -o rclone.program=<rclone> -r
rclone:DEST:<root>/repos/<repository-uuid>``: restic starts ``rclone serve restic --stdio``
for each command (full access, no listening socket) and that rclone reads the
``RCLONE_CONFIG_DEST_*`` variables it inherits; ``RCLONE_CONFIG=notfound`` keeps it from
looking for a configuration file (check D3). The password is derived from the master key
(HKDF label ``ferryway/v1/repo-password/<id>``), passed as ``RESTIC_PASSWORD`` in the child
environment only, never stored.

Exit codes of restic 0.20.0 (https://restic.readthedocs.io/en/stable/075_scripting.html; 10
and 11 since 0.17.0, 12 since 0.17.1): 10 repository missing, 11 locked, 12 wrong password.

Maintenance (:func:`maintenance`) runs only while no operation granted the repository is in
progress or "outcome unknown", and blocks new grants meanwhile (:mod:`.locks`); restic's own
locks are the second layer. Exit 11 means "busy, retry in the next window" (D4); the central
does not use ``--retry-lock``.
"""

import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Stack
from ferryway_central.db.models_destinations import (
    Destination,
    Repository,
    RepositoryStatus,
    StackDestination,
)
from ferryway_central.destinations import grants, kinds, rclone, store
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

EXIT_MISSING = 10
EXIT_LOCKED = 11
EXIT_WRONG_PASSWORD = 12
COMMAND_TIMEOUT = 120.0
MAINTENANCE_TIMEOUT = 6 * 3600.0
_SNAPSHOT_ID = re.compile(r"^[0-9a-f]{8,64}$")


def repository_path(repository_id: UUID) -> str:
    return f"{kinds.REPOS_DIR}/{repository_id}"


@dataclass
class Restic:
    """restic bound to one repository: arguments and environment (with the password)."""

    tools: rclone.Tools
    repository_id: UUID
    url: str
    env: dict[str, str] = field(repr=False)
    hidden: list[str] = field(repr=False)

    async def run(self, *args: str, timeout: float = COMMAND_TIMEOUT) -> rclone.Result:
        argv = ["-o", f"rclone.program={self.tools.rclone}", "-r", self.url, *args]
        return await rclone.run(self.tools.restic, argv, self.env, timeout=timeout)

    def error(self, result: rclone.Result) -> str:
        return rclone.safe_error(result, self.hidden)


@asynccontextmanager
async def restic_for(
    runtime: Runtime, destination: Destination, repository_id: UUID
) -> AsyncIterator[Restic]:
    keys = runtime.keys
    if keys is None:
        raise DestinationError("the central is not set up", code="not_ready", status=503)
    settings = store.settings_of(keys, destination)
    async with restic_with(runtime, settings, repository_id, ca_name=destination.id) as restic:
        yield restic


@asynccontextmanager
async def restic_with(
    runtime: Runtime,
    settings: kinds.Settings,
    repository_id: UUID,
    ca_name: object | None = None,
) -> AsyncIterator[Restic]:
    """restic on ``repository_id`` with explicit destination settings (also unsaved ones)."""
    keys = runtime.keys
    if keys is None:
        raise DestinationError("the central is not set up", code="not_ready", status=503)
    tools = rclone.Tools.of(runtime.settings)
    password = keys.repository_password(repository_id)
    with rclone.remote(tools, settings, ca_name=ca_name) as r:
        env = dict(r.env)
        env["RCLONE_CONFIG"] = "notfound"
        env["RESTIC_PASSWORD"] = password
        env["RESTIC_CACHE_DIR"] = str(tools.cache_dir)
        url = f"rclone:{r.repos}/{repository_id}"
        yield Restic(tools, repository_id, url, env, [password, *r.hidden])


async def opens_at(runtime: Runtime, settings: kinds.Settings, repository: Repository) -> bool:
    """True when ``repository`` opens with ``settings`` and has its stored restic id (used
    before saving new connection settings of a destination that holds repositories)."""
    async with restic_with(runtime, settings, repository.id) as restic:
        result = await restic.run("--no-lock", "cat", "config", "--json")
    config = _config(result.out) if result.code == 0 else None
    return config is not None and str(config.get("id", ""))[:64] == repository.restic_id


def _config(out: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def adopt_destination(runtime: Runtime, stack_id: UUID, destination_id: UUID) -> None:
    """A stack without a destination of its own takes the one its first schedule writes to:
    restores, checks and backups by hand then know where its copies are."""
    async with runtime.session_factory() as db:
        if await db.get(StackDestination, stack_id) is None:
            db.add(StackDestination(stack_id=stack_id, destination_id=destination_id))
            try:
                await db.commit()
            except IntegrityError:  # chosen (or the destination removed) at the same moment
                await db.rollback()


async def stack_destination(
    runtime: Runtime, stack_id: UUID, destination_id: UUID | None = None
) -> tuple[Stack, Destination]:
    """The stack and its destination, or ``destination_id`` when a schedule names one."""
    async with runtime.session_factory() as db:
        stack = await db.get(Stack, stack_id)
        if stack is None or stack.deleted_at is not None:
            raise DestinationError("stack not found", code="not_found", status=404)
        if destination_id is None:
            link = await db.get(StackDestination, stack_id)
            if link is None:
                raise DestinationError(
                    "choose a destination for this stack first", code="stack_has_no_destination"
                )
            destination_id = link.destination_id
        destination = await db.get(Destination, destination_id)
        if destination is None:
            raise DestinationError(
                "the destination was removed meanwhile", code=DESTINATION_REMOVED
            )
        if not destination.enabled:
            raise DestinationError(
                "the stack's destination is disabled", code="destination_disabled"
            )
        return stack, destination


DESTINATION_REMOVED = "destination_removed"
"""Refusal code (409): the destination was deleted while the request was being handled."""


async def repository_row(runtime: Runtime, stack_id: UUID, destination_id: UUID) -> Repository:
    """The repository row of (stack, destination), created when missing; a destination (or
    stack) deleted meanwhile is a :class:`DestinationError` ``destination_removed``."""
    async with runtime.session_factory() as db:
        row = await db.scalar(
            select(Repository).where(
                Repository.stack_id == stack_id, Repository.destination_id == destination_id
            )
        )
        if row is not None:
            return row
        row = Repository(
            stack_id=stack_id,
            destination_id=destination_id,
            status=RepositoryStatus.MISSING.value,
        )
        row.path = repository_path(row.id)
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            row = await db.scalar(
                select(Repository).where(
                    Repository.stack_id == stack_id, Repository.destination_id == destination_id
                )
            )
            if row is None:  # not a concurrent insert: the destination (or stack) is gone
                raise DestinationError(
                    "the destination was removed meanwhile", code=DESTINATION_REMOVED
                ) from None
        return row


@dataclass
class Ensured:
    repository: Repository
    created: bool
    message: str | None


async def ensure_repository(
    runtime: Runtime, stack_id: UUID, destination_id: UUID | None = None
) -> Ensured:
    """Open the stack's repository on its destination, creating it only when this row was
    never initialised (idempotent; run by the central, never by a node).

    - A row that already has a ``restic_id`` is never initialised again: when ``cat config``
      finds nothing (an unmounted share, a moved folder, another server), or finds a
      repository with another id, the row becomes ``missing`` and keeps its stored id, so a
      backup never starts on a fresh empty repository.
    - A wrong password is never re-initialised (``password_mismatch``).
    - A second ``init`` on an existing repository is refused by restic and leaves it untouched
      (D3), so a race between two first calls cannot overwrite data.
    - ``check_failed`` ("to verify") is kept when the repository opens, also after an ensure
      that failed in between (it is read from the stored check result): only a passing check
      (:func:`record_check`) clears it. The open error goes under ``ensure`` next to it."""
    _stack, destination = await stack_destination(runtime, stack_id, destination_id)
    row = await repository_row(runtime, stack_id, destination.id)
    initialised = row.restic_id is not None
    created = False
    message: str | None = None
    async with restic_for(runtime, destination, row.id) as restic:
        result = await restic.run("--no-lock", "cat", "config", "--json")
        if result.code == EXIT_MISSING and not initialised:
            init = await restic.run("init")
            if init.code == 0:
                created = True
                log.info("repository %s created on destination %s", row.id, destination.name)
            else:
                message = restic.error(init)
            result = await restic.run("--no-lock", "cat", "config", "--json")
        config = _config(result.out) if result.code == 0 else None
        values: dict[str, Any] = {}
        if config is not None:
            found_id = str(config.get("id", ""))[:64] or None
            if initialised and found_id != row.restic_id:
                status = RepositoryStatus.MISSING
                message = (
                    "another repository answers at this repository's path; it is not used "
                    "(check the destination's folder and server)"
                )
                # No own alert event (specification): the next backup of the stack fails
                # with repository_missing and raises "backup failed".
                log.error("repository %s: %s", row.id, message)
            else:
                last_check = row.last_check_result or {}
                status = (
                    RepositoryStatus.CHECK_FAILED
                    if row.status == RepositoryStatus.CHECK_FAILED.value
                    or last_check.get("ok") is False
                    else RepositoryStatus.READY
                )
                values = {
                    "restic_id": found_id,
                    "chunker_polynomial": str(config.get("chunker_polynomial", ""))[:32] or None,
                    "repo_version": config.get("version")
                    if isinstance(config.get("version"), int)
                    else None,
                }
                message = None
        elif result.code == EXIT_WRONG_PASSWORD:
            status = RepositoryStatus.PASSWORD_MISMATCH
            message = "the repository does not open with the password derived from the master key"
            # No own alert event: the next backup fails (repository_password) and alerts.
            log.error("repository %s: %s", row.id, message)
        elif result.code == EXIT_MISSING and initialised:
            status = RepositoryStatus.MISSING
            message = (
                "the repository is no longer found on the destination and is not created again "
                "(check the destination's mount, folder and server)"
            )
            # No own alert event: the next backup fails (repository_missing) and alerts.
            log.error("repository %s: %s", row.id, message)
        else:
            status = (
                RepositoryStatus.MISSING
                if result.code == EXIT_MISSING
                else RepositoryStatus.UNREACHABLE
            )
            message = message or restic.error(result)
    async with runtime.session_factory() as db:
        fresh = await db.get(Repository, row.id)
        assert fresh is not None
        fresh.status = status.value
        for key, value in values.items():
            setattr(fresh, key, value)
        result_now = dict(fresh.last_check_result or {})  # a new dict: the change is saved
        if message:
            result_now["ensure"] = message
        else:
            result_now.pop("ensure", None)
        fresh.last_check_result = result_now or None
        await db.commit()
        await db.refresh(fresh)
    return Ensured(fresh, created, message)


# --- maintenance -------------------------------------------------------------------------


class Maintenance:
    """restic commands on one repository while the central holds it (see :func:`maintenance`)."""

    def __init__(self, restic: Restic) -> None:
        self.restic = restic

    async def _run(self, *args: str, timeout: float = MAINTENANCE_TIMEOUT) -> rclone.Result:
        result = await self.restic.run(*args, timeout=timeout)
        if result.code == EXIT_LOCKED:
            raise DestinationError(
                "restic reports the repository locked; retry in the next window",
                code="repository_locked",
            )
        if result.code != 0:
            raise DestinationError(self.restic.error(result), code="restic_failed", status=502)
        return result

    async def snapshots(self) -> list[dict[str, Any]]:
        result = await self._run("snapshots", "--json", timeout=COMMAND_TIMEOUT)
        data = json.loads(result.out or b"[]")
        return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []

    async def forget(self, snapshot_ids: list[str]) -> None:
        """Forget exactly these snapshots (never a policy: retention decides the IDs)."""
        if not snapshot_ids:
            return
        if not all(_SNAPSHOT_ID.match(i) for i in snapshot_ids):
            raise DestinationError("invalid snapshot id", code="invalid_snapshot", status=422)
        await self._run("forget", *snapshot_ids)

    async def prune(self) -> None:
        await self._run("prune")

    async def check(self, subset: int, of: int = 8) -> str:
        """``check --read-data-subset=<subset>/<of>``; the safe output tail."""
        if not 1 <= subset <= of:
            raise ValueError("subset out of range")
        result = await self._run("check", f"--read-data-subset={subset}/{of}")
        tail = result.out.decode("utf-8", "replace").strip().splitlines()[-1:]
        return rclone.redact(tail[0], self.restic.hidden)[:300] if tail else "ok"

    async def unlock(self) -> None:
        """Remove every lock (the central's stale ones, or a node's left after its grant
        ended: it may not delete them any more; D2)."""
        await self._run("unlock", "--remove-all", timeout=COMMAND_TIMEOUT)


@asynccontextmanager
async def maintenance(runtime: Runtime, repository_id: UUID) -> AsyncIterator[Maintenance]:
    """Hold the repository for the central's maintenance: refused (409 ``repository_busy``)
    while an operation that was granted this repository is still sent, running or "outcome
    unknown" (also after its grant expired or was ended by a revocation: the block stays until
    the agent reports or an administrator closes the operation; specification), while the
    central itself writes to it (``LOCKS.central_writer``), or while another maintenance runs;
    new grants are refused until it ends. Stage 9 maintenance holds the repository with
    :func:`ferryway_central.maintenance.locks.hold` instead (this layer plus the exclusive
    ``resource_locks`` row)."""
    async with LOCKS.guard(repository_id):
        async with runtime.session_factory() as db:
            repo = await db.get(Repository, repository_id)
            if repo is None:
                raise DestinationError("repository not found", code="not_found", status=404)
            held = await grants.held_on_repository(db, repository_id)
            destination = await db.get(Destination, repo.destination_id)
            assert destination is not None
        if held or LOCKS.has_writers(repository_id):
            raise DestinationError("an operation is using this repository", code="repository_busy")
        if not LOCKS.mark(repository_id):
            raise DestinationError("maintenance already running", code="repository_busy")
    try:
        async with restic_for(runtime, destination, repository_id) as restic:
            yield Maintenance(restic)
    finally:
        LOCKS.release(repository_id)


async def record_check(
    runtime: Runtime, repository_id: UUID, ok: bool, detail: str, now: datetime | None = None
) -> None:
    """Store the result of a ``check`` (status ``check_failed`` when it failed)."""
    async with runtime.session_factory() as db:
        repo = await db.get(Repository, repository_id)
        if repo is None:
            return
        repo.last_check_at = now or utcnow()
        repo.last_check_result = {"ok": ok, "detail": detail[:300]}
        repo.status = (RepositoryStatus.READY if ok else RepositoryStatus.CHECK_FAILED).value
        await db.commit()
