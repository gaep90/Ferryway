"""The central's repository locks: never a data grant and maintenance on the same repository
at the same time (stage 5 check D4: a node holding a write grant may delete any lock file,
and restic's own locks make maintenance exit 11 while a node backs up).

One process holds the database (single-instance lease), so the locks live in memory:

- ``guard(id)``: a short critical section around "check, then commit" of a grant or of the
  start of maintenance.
- ``maintenance``: set while the central runs restic on the repository; grant creation refuses
  it, and maintenance refuses to start while a grant is in force.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID


class RepositoryLocks:
    def __init__(self) -> None:
        self._guards: dict[UUID, asyncio.Lock] = {}
        self._maintenance: set[UUID] = set()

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


LOCKS = RepositoryLocks()
