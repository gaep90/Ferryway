"""Ending a child process for good: killed, reaped, its pipes closed.

``Process.wait()`` returns when the process has exited (CPython gh-119710), not when its pipes are
closed. asyncio closes them at end of file, which does not come while another process still holds
the write end (a child of the killed program), and is not noticed when the loop ends, or the
waiting task is cancelled again, before the loop reads it. The transport then stays open
(``unclosed transport ... returncode=-9`` when it is collected), with its file descriptors.

asyncio has no public call that closes a process's pipes: the
transport's ``close()`` is what ``Process`` itself uses at the end (CPython 3.13,
``asyncio/subprocess.py`` ``_maybe_close_transport``, ``asyncio/base_subprocess.py`` ``close``).
"""

import asyncio
import contextlib
import os
import signal


def release(proc: asyncio.subprocess.Process) -> None:
    """Close the pipes of ``proc`` (and kill it if it still runs). Does nothing when asyncio
    closed them already."""
    transport: asyncio.SubprocessTransport = proc._transport  # type: ignore[attr-defined]
    transport.close()


async def kill(proc: asyncio.subprocess.Process, *, group: bool = False) -> None:
    """SIGKILL ``proc`` (``group``: its process group, when it was started in its own session),
    wait for its exit and close its pipes, also when this wait is cancelled in turn."""
    try:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if group:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            await proc.wait()
    finally:
        release(proc)
        # The pipes are closed by callbacks of the next pass of the loop.
        await asyncio.sleep(0)
