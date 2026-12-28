"""Errors while handling one agent frame stay with that frame (phase 2, open point 1).

An exception used to end the whole agent connection: every other operation of the node lost
its live state, fast reads ended ``unknown``, and a frame that always failed (or a database
that was busy for a while) made the agent reconnect without end. Now the connection stays open:

- the error is logged by type and place only (:func:`describe`): its text could carry what the
  frame held (a definition, a log line);
- a frame the agent sends **once per connection** is handled again in the background until it
  succeeds or the connection ends (:func:`retry`): ``OperationResult`` (kept by the agent and sent
  again only after a reconnection), ``OperationAccepted``, ``OperationRejected`` and ``Resync``
  (without it nothing is sent to the node). Their handlers change an operation only from the
  states they expect, so a repeated or late one does nothing;
- a result that still cannot be stored after :data:`RETRY_DELAYS` leaves its operation
  ``unknown``, the state an administrator can close and the node's next Resync resolves;
- the others need no retry: the agent sends log lines again without a ``LogAck``, a heartbeat, a
  progress or an inventory is followed by the next one, the steps travel again with the result,
  and a requested inventory ends at its deadline.

When the connection ends the retries end too: the agent sends all of it again on the next one.
"""

import asyncio
import itertools
import logging
import traceback
from collections.abc import Awaitable, Callable

from ferryway_central.channel.registry import ChannelHub, Connection, ConnectionClosedError

log = logging.getLogger(__name__)

RETRY_DELAYS: tuple[float, ...] = (2.0, 10.0, 30.0)
"""Seconds before the first retries of a frame; then every :data:`RETRY_LAST`."""
RETRY_LAST = 60.0
MAX_RETRYING = 64
"""Frames of one connection waiting for a retry (the node chooses what it sends)."""

_PACKAGE = "ferryway_central"


def describe(err: BaseException) -> str:
    """Type of ``err`` and the last line of the central's own code it went through; never its
    message."""
    place = ""
    for frame in traceback.extract_tb(err.__traceback__):
        path = frame.filename.replace("\\", "/")
        if f"/{_PACKAGE}/" in path:
            place = f" at {path.rsplit(f'/{_PACKAGE}/', 1)[1]}:{frame.lineno}"
    return f"{type(err).__name__}{place}"


async def _repeat(
    conn: Connection,
    what: str,
    action: Callable[[], Awaitable[object]],
    give_up: Callable[[], Awaitable[object]] | None,
) -> None:
    for attempt, delay in enumerate(
        itertools.chain(RETRY_DELAYS, itertools.repeat(RETRY_LAST)), start=1
    ):
        if await conn.ended_within(delay):
            return
        try:
            await action()
        except ConnectionClosedError:
            return
        except Exception as err:
            log.warning(
                "node %s: %s still not handled (retry %d): %s",
                conn.node_name,
                what,
                attempt,
                describe(err),
            )
            if give_up is not None and attempt >= len(RETRY_DELAYS):
                try:
                    await give_up()
                except Exception as err2:  # tried again after the next failure
                    log.error("node %s: %s: %s", conn.node_name, what, describe(err2))
        else:
            log.info("node %s: %s handled at retry %d", conn.node_name, what, attempt)
            return


def retry(
    hub: ChannelHub,
    conn: Connection,
    what: str,
    action: Callable[[], Awaitable[object]],
    *,
    give_up: Callable[[], Awaitable[object]] | None = None,
) -> bool:
    """Run ``action`` again in the background until it succeeds or ``conn`` ends. ``what`` names
    it in the log (a frame kind and an operation id, no content) and is retried once at a time.
    ``give_up`` runs after the third failed retry and after each later one. False: too many
    retries are waiting on this connection and this one was not taken."""
    if what in conn.retrying:
        return True
    if len(conn.retrying) >= MAX_RETRYING:
        return False
    conn.retrying.add(what)
    task = asyncio.ensure_future(_repeat(conn, what, action, give_up))
    task.add_done_callback(lambda _t: conn.retrying.discard(what))
    hub.track(task)
    return True


async def entry(
    hub: ChannelHub, conn: Connection, what: str, action: Callable[[], Awaitable[object]]
) -> None:
    """Run ``action`` (one entry of a Resync); an error is logged and the entry handled again
    in the background, so the entries after it and the node's queue go on."""
    try:
        await action()
    except ConnectionClosedError:
        raise
    except Exception as err:
        log.error("node %s: %s not handled: %s", conn.node_name, what, describe(err))
        retry(hub, conn, what, action)
