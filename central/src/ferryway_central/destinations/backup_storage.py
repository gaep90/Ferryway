"""Stage 5 behind the backup's storage interface (:class:`ferryway_central.backup.storage.
BackupStorage`), set as ``Runtime.backup_storage`` by the application.

- :meth:`DestinationStorage.repository_for`: the stack's destination (``stack_destinations``)
  and its repository row there, created when missing (one repository per stack).
- :meth:`DestinationStorage.ensure_repository`: :func:`.repositories.ensure_repository`
  (opens it, ``init`` only for a row never initialised); a repository that is missing, does
  not take its password or does not answer fails the preparation, stack untouched.
- :meth:`DestinationStorage.space`: the free space read by ``rclone about`` (read again when
  the stored value is older than :data:`SPACE_MAX_AGE`; a backend that reports nothing gives
  ``None`` and no check).
- :meth:`DestinationStorage.restic`: the central's full access
  (``restic -r rclone:DEST:<root>/repos/<id>``), one restic process per call, with the
  destination's environment and the derived password in the child environment only.

Messages are generic on purpose: they are shown to users and stored, so they never carry a
destination path, host or credential (the restic error stays in the server log, redacted).
"""

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from ferryway_central.backup.storage import RepositoryRef, Space, StorageError
from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import Destination, Repository, RepositoryStatus
from ferryway_central.destinations import repositories
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.restic import DEFAULT_TIMEOUT, ResticProcess
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

SPACE_MAX_AGE = timedelta(minutes=10)

_CODES = {
    "stack_has_no_destination": "no_destination",
    "not_found": "stack_missing",
}
_ENSURE_FAILURES = {
    RepositoryStatus.MISSING.value: (
        "repository_missing",
        "the stack's repository was not found at its destination and is not created again; "
        "check the destination's mount, folder and server",
    ),
    RepositoryStatus.PASSWORD_MISMATCH.value: (
        "repository_password",
        "the stack's repository does not open with the password derived from the master key",
    ),
    RepositoryStatus.UNREACHABLE.value: (
        "destination_unreachable",
        "the destination did not answer; check the destination on the Destinations page",
    ),
}


def _storage_error(err: DestinationError) -> StorageError:
    return StorageError(str(err), code=_CODES.get(err.code, err.code))


class DestinationStorage:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime

    async def repository_for(
        self, stack_id: UUID, destination_id: UUID | None = None
    ) -> RepositoryRef:
        try:
            if destination_id is not None:
                await repositories.adopt_destination(self.runtime, stack_id, destination_id)
            _stack, destination = await repositories.stack_destination(
                self.runtime, stack_id, destination_id
            )
            row = await repositories.repository_row(self.runtime, stack_id, destination.id)
        except DestinationError as err:
            raise _storage_error(err) from None
        return RepositoryRef(row.id, row.destination_id)

    async def _stack_of(self, repository_id: UUID) -> UUID:
        async with self.runtime.session_factory() as db:
            row = await db.get(Repository, repository_id)
        if row is None:
            raise StorageError("the stack's repository no longer exists", code="no_destination")
        return row.stack_id

    async def ensure_repository(
        self, repository_id: UUID, destination_id: UUID | None = None
    ) -> None:
        stack_id = await self._stack_of(repository_id)
        try:
            ensured = await repositories.ensure_repository(self.runtime, stack_id, destination_id)
        except DestinationError as err:
            raise _storage_error(err) from None
        if ensured.repository.id != repository_id:
            # The stack's destination changed between the dispatch and now (a plain change, or
            # a "keep" destination change: owner decision of 11 Dec).
            raise StorageError(
                "the stack's destination changed; start the backup again",
                code="destination_changed",
            )
        failure = _ENSURE_FAILURES.get(ensured.repository.status)
        if failure is not None:
            raise StorageError(failure[1], code=failure[0])

    async def space(self, repository_id: UUID) -> Space:
        async with self.runtime.session_factory() as db:
            repo = await db.get(Repository, repository_id)
            destination = await db.get(Destination, repo.destination_id) if repo else None
        if destination is None:
            raise StorageError("the stack's repository no longer exists", code="no_destination")
        stale = destination.space_at is None or utcnow() - destination.space_at > SPACE_MAX_AGE
        supervisor = self.runtime.destinations
        if stale and supervisor is not None:
            try:
                await supervisor.refresh_space(destination.id)
            except Exception:  # an old value (or none) is still usable
                log.warning("could not read the free space of destination %s", destination.name)
            async with self.runtime.session_factory() as db:
                destination = await db.get(Destination, destination.id) or destination
        return Space(destination.space_free, destination.space_total)

    def restic(self, repository_id: UUID) -> "DestinationRestic":
        return DestinationRestic(self.runtime, repository_id)


class DestinationRestic:
    """:class:`ferryway_central.restic.Restic` over a stage 5 destination; each call opens the
    destination's environment, runs one restic command and closes it."""

    def __init__(self, runtime: Runtime, repository_id: UUID) -> None:
        self.runtime = runtime
        self.repository_id = repository_id

    @asynccontextmanager
    async def _process(self) -> AsyncIterator[ResticProcess]:
        async with self.runtime.session_factory() as db:
            repo = await db.get(Repository, self.repository_id)
            destination = await db.get(Destination, repo.destination_id) if repo else None
        if destination is None:
            raise StorageError("the stack's repository no longer exists", code="no_destination")
        try:
            async with repositories.restic_for(self.runtime, destination, self.repository_id) as r:
                yield ResticProcess(
                    repository=r.url,
                    env=r.env,
                    program=str(r.tools.restic),
                    extra_args=("-o", f"rclone.program={r.tools.rclone}"),
                    timeout=DEFAULT_TIMEOUT,
                    hidden=tuple(r.hidden),
                )
        except DestinationError as err:
            raise _storage_error(err) from None

    async def snapshots(self, tags: Sequence[str]) -> list[dict[str, Any]]:
        async with self._process() as p:
            return await p.snapshots(tags)

    async def ls(self, snapshot_id: str) -> list[dict[str, Any]]:
        async with self._process() as p:
            return await p.ls(snapshot_id)

    async def backup(
        self, root: Path, *, host: str, tags: Sequence[str], parent: str | None
    ) -> dict[str, Any]:
        async with self._process() as p:
            return await p.backup(root, host=host, tags=tags, parent=parent)

    async def unlock_remove_all(self) -> None:
        async with self._process() as p:
            await p.unlock_remove_all()

    async def dump(self, snapshot_id: str, path: str) -> bytes:
        async with self._process() as p:
            return await p.dump(snapshot_id, path)
