"""Child processes that end for good: killed, reaped, their pipes closed.

``Process.wait()`` returns when the process has exited (CPython gh-119710), not when its pipes are
closed. asyncio closes them at end of file, which does not come while another process still holds
the write end (a child of the killed program), and is not noticed when the loop ends, or the
waiting task is cancelled again, before the loop reads it. The transport then stays open
(``unclosed transport ... returncode=-9`` when it is collected), with its file descriptors.

asyncio has no public call that closes a process's pipes: the
transport's ``close()`` is what ``Process`` itself uses at the end (CPython 3.13,
``asyncio/subprocess.py`` ``_maybe_close_transport``, ``asyncio/base_subprocess.py`` ``close``).

A cancellation while the process starts needs :func:`start`: the program already runs while
asyncio connects its pipes one after the other, and its ``close()`` skips those not connected yet
(``_connect_pipes`` in the same file goes on and connects them with nobody left to close them).
"""

import asyncio
import contextlib
import os
import signal
from typing import Any


def release(proc: asyncio.subprocess.Process) -> None:
    """Close the pipes of ``proc`` (and kill it if it still runs). Does nothing when asyncio
    closed them already."""
    transport: asyncio.SubprocessTransport = proc._transport  # type: ignore[attr-defined]
    transport.close()


async def start(*argv: str, **options: Any) -> asyncio.subprocess.Process:
    """``asyncio.create_subprocess_exec``; cancelled, it lets the start end (a few passes of the
    loop), then kills the process and closes its pipes before the cancellation goes on."""
    group = bool(options.get("start_new_session"))
    starting = asyncio.ensure_future(asyncio.create_subprocess_exec(*argv, **options))
    try:
        return await asyncio.shield(starting)
    except asyncio.CancelledError:
        try:
            await asyncio.wait({starting})
        except asyncio.CancelledError:  # cancelled again: no more waiting
            starting.add_done_callback(lambda done: _discard(done, group))
            raise
        if not starting.cancelled() and starting.exception() is None:
            await kill(starting.result(), group=group)
        raise


def _discard(starting: asyncio.Future[asyncio.subprocess.Process], group: bool) -> None:
    if starting.cancelled() or starting.exception() is not None:
        return
    proc = starting.result()
    if proc.returncode is None:
        _sigkill(proc, group)
    release(proc)


def _sigkill(proc: asyncio.subprocess.Process, group: bool) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if group:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


async def kill(proc: asyncio.subprocess.Process, *, group: bool = False) -> None:
    """SIGKILL ``proc`` (``group``: its process group, when it was started in its own session),
    wait for its exit and close its pipes, also when this wait is cancelled in turn."""
    try:
        if proc.returncode is None:
            _sigkill(proc, group)
            await proc.wait()
    finally:
        release(proc)
        # The pipes are closed by callbacks of the next pass of the loop.
        await asyncio.sleep(0)
