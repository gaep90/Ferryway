"""Live channel connections, at most one per node.

A :class:`Connection` wraps the WebSocket of one agent connection with its own id. The
:class:`ChannelHub` keeps the current connection of each node: registering a new connection
returns the one it replaces, which the caller closes with ``Refused{SUPERSEDED}``. A closing
connection changes the node's state only while it is still the current one; callers hold
:meth:`ChannelHub.node_lock` around "check current + write the node row" so an older
connection can never overwrite what a newer one wrote.

Sending is serialised per connection. :meth:`Connection.close` may be called from another task
(revocation, superseding, shutdown): it stops :meth:`Connection.next_message` too.

Admission (:meth:`ChannelHub.admit`, checked before the WebSocket is accepted): at most
:data:`MAX_OPEN_SESSIONS` channel handlers at once, and at most
:data:`MAX_UNREGISTERED_PER_CERTIFICATE` per client certificate that have not yet been
registered (before Hello, or refused). A registered connection no longer counts towards the
second limit, so reconnecting (which supersedes the registered one) is never refused by it.
uvicorn's ``limit_concurrency`` cannot do this: WebSocket upgrades skip that check (uvicorn
0.56.0, ``protocols/http/h11_impl.py``, the upgrade branch returns before it).
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from starlette.websockets import WebSocket

from ferryway_central.channel import protocol
from ferryway_central.clock import utcnow
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

log = logging.getLogger(__name__)

SEND_TIMEOUT = 10.0
MAX_OPEN_SESSIONS = 256
"""Channel handlers running at once (the specification starts with 4-5 nodes)."""
MAX_UNREGISTERED_PER_CERTIFICATE = 2
"""Connections of one client certificate that are not (yet) the node's registered one."""


class ConnectionClosedError(Exception):
    """The connection is closing or closed."""


@dataclass(eq=False)
class Connection:
    """One agent connection. ``last_frame_at`` is updated by the handler on every frame."""

    websocket: WebSocket = field(repr=False)
    node_id: UUID
    node_name: str
    certificate_id: UUID
    certificate_not_after: datetime | None = None
    """Expiry of the certificate this connection was opened with (the monitor closes the
    connection when it has passed)."""
    protocol_version: int = 0
    id: UUID = field(default_factory=uuid.uuid4)
    opened_at: datetime = field(default_factory=utcnow)
    last_frame_at: datetime = field(default_factory=utcnow)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _closing: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    close_code: int | None = None
    retrying: set[str] = field(default_factory=set, repr=False)
    """Frames being handled again (:mod:`.contain`)."""

    @property
    def closing(self) -> bool:
        return self._closing.is_set()

    async def send(self, frame: pb.Frame) -> None:
        if self.closing:
            raise ConnectionClosedError
        async with self._send_lock:
            try:
                async with asyncio.timeout(SEND_TIMEOUT):
                    await self.websocket.send_bytes(protocol.encode(frame))
            except Exception as err:
                raise ConnectionClosedError from err

    async def close(self, code: int, reason: str = "", refused: pb.Frame | None = None) -> None:
        """Send ``refused`` (if given), then close the socket. Idempotent; never raises."""
        if self.closing:
            return
        self._closing.set()
        self.close_code = code
        with contextlib.suppress(Exception):
            async with self._send_lock, asyncio.timeout(SEND_TIMEOUT):
                if refused is not None:
                    await self.websocket.send_bytes(protocol.encode(refused))
                await self.websocket.close(code, reason)

    def end(self) -> None:
        """The handler is over: nothing is sent any more and the waits on it end."""
        self._closing.set()

    async def ended_within(self, seconds: float) -> bool:
        """Wait up to ``seconds``; True as soon as the connection is closing or over."""
        try:
            async with asyncio.timeout(seconds):
                await self._closing.wait()
        except TimeoutError:
            return False
        return True

    async def next_message(self) -> dict[str, Any] | None:
        """Next ASGI message from the agent, or None once :meth:`close` was called or the
        peer disconnected."""
        if self.closing:
            return None
        receive = asyncio.ensure_future(self.websocket.receive())
        closing = asyncio.ensure_future(self._closing.wait())
        try:
            done, _ = await asyncio.wait({receive, closing}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (receive, closing):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
        if receive not in done or receive.cancelled() or receive.exception() is not None:
            return None
        message: dict[str, Any] = dict(receive.result())
        if message.get("type") == "websocket.disconnect":
            self._closing.set()
            return None
        return message


class ChannelHub:
    """Registry of the current connection of each node, and of every running handler."""

    def __init__(self) -> None:
        self._current: dict[UUID, Connection] = {}
        self._locks: dict[UUID, asyncio.Lock] = {}
        self._handlers: set[asyncio.Task[Any]] = set()
        self._renewal_attempts: dict[UUID, datetime] = {}
        self._open_sessions = 0
        self._unregistered: dict[str, int] = {}

    def node_lock(self, node_id: UUID) -> asyncio.Lock:
        lock = self._locks.get(node_id)
        if lock is None:
            lock = self._locks[node_id] = asyncio.Lock()
        return lock

    def renewal_attempt(self, node_id: UUID, now: datetime, interval: timedelta) -> bool:
        """Record a renewal request of the node; False (not recorded) when its previous one is
        younger than ``interval``. Kept across the node's connections."""
        last = self._renewal_attempts.get(node_id)
        if last is not None and last <= now < last + interval:
            return False
        self._renewal_attempts[node_id] = now
        return True

    def admit(self, certificate: str) -> bool:
        """Count a new session of the client certificate ``certificate`` (fingerprint), as
        unregistered; False (nothing counted) when a limit of the module docstring is reached.
        Every admitted session calls :meth:`settle` (if it registers) and :meth:`leave`."""
        if self._open_sessions >= MAX_OPEN_SESSIONS:
            return False
        if self._unregistered.get(certificate, 0) >= MAX_UNREGISTERED_PER_CERTIFICATE:
            return False
        self._open_sessions += 1
        self._unregistered[certificate] = self._unregistered.get(certificate, 0) + 1
        return True

    def settle(self, certificate: str) -> None:
        """The admitted session registered its connection: it no longer counts as
        unregistered."""
        left = self._unregistered.get(certificate, 0) - 1
        if left > 0:
            self._unregistered[certificate] = left
        else:
            self._unregistered.pop(certificate, None)

    def leave(self, certificate: str, *, settled: bool) -> None:
        """The admitted session ended."""
        self._open_sessions = max(0, self._open_sessions - 1)
        if not settled:
            self.settle(certificate)

    def register(self, conn: Connection) -> Connection | None:
        """Make ``conn`` the node's current connection; returns the one it replaces."""
        old = self._current.get(conn.node_id)
        self._current[conn.node_id] = conn
        return old if old is not conn else None

    def unregister(self, conn: Connection) -> bool:
        """Forget ``conn``; True if it was the node's current connection."""
        if self._current.get(conn.node_id) is conn:
            del self._current[conn.node_id]
            return True
        return False

    def is_current(self, conn: Connection) -> bool:
        return self._current.get(conn.node_id) is conn

    def get(self, node_id: UUID) -> Connection | None:
        return self._current.get(node_id)

    def connections(self) -> list[Connection]:
        return list(self._current.values())

    def reachable(self, node_id: UUID, now: datetime | None = None) -> bool:
        """Channel open and last frame younger than :data:`protocol.REACHABLE_WINDOW`."""
        conn = self._current.get(node_id)
        if conn is None or conn.closing:
            return False
        return (now or utcnow()) - conn.last_frame_at < protocol.REACHABLE_WINDOW

    async def close_node(
        self, node_id: UUID, reason: pb.RefusedReason, detail: str, code: int
    ) -> bool:
        """Refuse and close the node's current connection, if any; True if one was open."""
        async with self.node_lock(node_id):
            conn = self._current.get(node_id)
            if conn is None:
                return False
        await conn.close(code, detail, protocol.refused(reason, detail))
        return True

    def track(self, task: asyncio.Task[Any]) -> None:
        """Remember a running handler task (waited for at shutdown)."""
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)

    async def close_all(self, timeout: float = 5.0) -> None:
        """Close every connection (central shutdown) and wait for the handlers to finish."""
        closing: list[Awaitable[None]] = [
            conn.close(protocol.CLOSE_GOING_AWAY, "central shutting down")
            for conn in self.connections()
        ]
        await asyncio.gather(*closing, return_exceptions=True)
        pending = [task for task in self._handlers if not task.done()]
        if pending:
            _, still = await asyncio.wait(pending, timeout=timeout)
            for task in still:
                task.cancel()
