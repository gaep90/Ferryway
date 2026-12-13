"""Background loops that stop between runs.

Cancelling a task while it is inside a database session leaves the pooled connection
unreturned (on SQLite the connection is only closed by the garbage collector). Loops that use
the database therefore wait with :func:`pause` and are ended with :func:`stop_task`: the run in
progress finishes, then the loop returns. A loop that does not end in time is cancelled.
"""

import asyncio
import contextlib
from datetime import timedelta

STOP_TIMEOUT = 15.0
"""Seconds a loop has to finish its current run at shutdown (longer than one HTTP send)."""


async def pause(stop: asyncio.Event, every: timedelta) -> bool:
    """Wait for ``every`` or until ``stop`` is set; True when the loop must end."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), every.total_seconds())
    return stop.is_set()


async def stop_task(
    stop: asyncio.Event, task: asyncio.Task[None], timeout: float = STOP_TIMEOUT
) -> None:
    """Ask a loop to end at its next pause and wait for it; cancel it after ``timeout`` and
    wait for that too (a task is never cancelled a second time before it has ended)."""
    stop.set()
    _, pending = await asyncio.wait({task}, timeout=timeout)
    for late in pending:
        late.cancel()
    for late in pending:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await late
