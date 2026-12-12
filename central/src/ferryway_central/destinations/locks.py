"""The central's repository locks: never a data grant and maintenance on the same repository
at the same time (stage 5 check D4: a node holding a write grant may delete any lock file,
and restic's own locks make maintenance exit 11 while a node backs up).

One process holds the database (single-instance lease), so the locks live in memory:

- ``guard(id)``: a short critical section around "check, then commit" of a grant or of the
  start of maintenance.
- ``maintenance``: set while the central runs restic on the repository; grant creation refuses
  it, and maintenance refuses to start while a grant is in force.
- ``central_writer``: held while the central itself writes to the repository outside any
  operation lock (the stage 6 metadata retry runs ``restic backup``). Maintenance refuses to
  start while one is held, and a writer is refused while maintenance runs, so a restic lock
  the maintenance finds is never the central's own live one (stage 9, stale locks).

Stage 9 takes ``maintenance`` together with the exclusive ``resource_locks`` row of stage 6
(:mod:`ferryway_central.maintenance.locks`): one repository lock in two layers.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID


class RepositoryBusyError(Exception):
    """The central maintains the repository: a central write waits for the next attempt."""


class RepositoryLocks:
    def __init__(self) -> None:
        self._guards: dict[UUID, asyncio.Lock] = {}
        self._maintenance: set[UUID] = set()
        self._writers: dict[UUID, int] = {}

    @asynccontextmanager
    async def guard(self, repository_id: UUID) -> AsyncIterator[None]:
        lock = self._guards.setdefault(repository_id, asyncio.Lock())
        async with lock:
            yield

    def in_maintenance(self, repository_id: UUID) -> bool:
        return repository_id in self._maintenance

    def mark(self, repository_id: UUID) -> bool:
        """Start maintenance; False when it is already running."""
        if repository_id in self._maintenance:
            return False
        self._maintenance.add(repository_id)
        return True

    def release(self, repository_id: UUID) -> None:
        self._maintenance.discard(repository_id)

    def has_writers(self, repository_id: UUID) -> bool:
        return self._writers.get(repository_id, 0) > 0

    @asynccontextmanager
    async def central_writer(self, repository_id: UUID) -> AsyncIterator[None]:
        """Hold while the central writes to the repository outside an operation lock;
        :class:`RepositoryBusyError` while maintenance runs."""
        async with self.guard(repository_id):
            if repository_id in self._maintenance:
                raise RepositoryBusyError("the central is maintaining this repository")
            self._writers[repository_id] = self._writers.get(repository_id, 0) + 1
        try:
            yield
        finally:
            left = self._writers.get(repository_id, 1) - 1
            if left > 0:
                self._writers[repository_id] = left
            else:
                self._writers.pop(repository_id, None)


LOCKS = RepositoryLocks()
