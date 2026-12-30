"""Life cycle of one agent connection (``GET /agent/v1/channel`` on the internal port).

1. Identify the node from the forwarded certificate fingerprint (read only); unknown or
   revoked: ``Refused`` and close (:data:`~.protocol.CLOSE_REFUSED`).
2. The first frame must be ``Hello`` within :data:`~.protocol.HELLO_TIMEOUT`; pick the highest
   common protocol version or refuse with ``Refused{PROTOCOL_VERSION}``. Offered versions that
   cannot be real are ignored (:func:`~.protocol.sane_versions`).
3. Under the node lock and in one transaction: re-read the node and the certificate. The
   certificate's current status decides, not the one seen at identification: ``pending`` is
   activated (conditional update; refused if it was revoked meanwhile), ``active`` is accepted
   as is (a ``CertificateInstalled`` handled on the agent's previous connection may have
   activated it since), anything else or an expired one is refused. Then update the node from
   Hello and register the connection (an older one of the same node gets
   ``Refused{SUPERSEDED}``); reply ``Welcome``.
4. Then: every frame updates the connection's last frame time in memory; ``last_seen_at`` is
   written at most every :data:`LAST_SEEN_FLUSH` and when the connection ends (the API shows
   the in-memory value of an open connection). Heartbeats carry Docker health and the agent
   clock (stored at most every :data:`HEARTBEAT_MIN_GAP`); renewal frames run
   :mod:`.renewal`, at most one per node every :func:`.renewal.min_interval`. Inventory and
   operation frames go to :mod:`ferryway_central.operations.dispatcher` (stage 4); backup
   frames (progress, logs, steps, Resync) to :mod:`ferryway_central.backup.service` (stage
   6), which also fills ``Welcome.log_acks``. More than
   :data:`MAX_FRAMES_PER_WINDOW` frames or :data:`MAX_BYTES_PER_WINDOW` bytes in
   :data:`FRAME_WINDOW_SECONDS` close the connection.
   An error while handling one frame stays with it (:mod:`.contain`): the connection goes on.
5. On close the node is marked disconnected only if this is still its current connection.
   The node monitor closes a connection whose certificate has expired.

One binary WebSocket message carries one ``Frame``; text messages and frames over
:data:`~.protocol.MAX_FRAME_BYTES` (Hello: :data:`~.protocol.MAX_HELLO_BYTES`) close the
connection.

Before the WebSocket is accepted the session must be admitted by
:meth:`~.registry.ChannelHub.admit` (limits on open sessions, and on sessions of one
certificate that are not registered); otherwise the handshake is refused (HTTP 403) and the
agent retries with backoff. The server reads at most one message ahead of the handler:
uvicorn's sans-I/O WebSocket protocol pauses the transport after each complete message until
the application receives it (uvicorn 0.56.0,
``protocols/websockets/websockets_sansio_impl.py``, ``send_receive_event_to_app`` and
``receive``), so a node cannot make the central buffer many large frames.
"""

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from sqlalchemy import update
from starlette.websockets import WebSocket

from ferryway_central.channel import contain, identity, protocol, renewal
from ferryway_central.channel.registry import Connection, ConnectionClosedError
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Certificate, CertificateStatus, Node, NodeStatus
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.runtime import Runtime
from ferryway_central.security import pki

log = logging.getLogger(__name__)

_TEXT_LIMITS = {
    "agent_version": 64,
    "docker_version": 64,
    "docker_api_version": 16,
    "docker_engine_id": 128,
    "architecture": 16,
    "docker_error": 512,
}


LAST_SEEN_FLUSH = timedelta(seconds=10)
HEARTBEAT_MIN_GAP = timedelta(seconds=5)
MAX_FRAMES_PER_WINDOW = 500
MAX_BYTES_PER_WINDOW = 64 * 1024 * 1024
FRAME_WINDOW_SECONDS = 10.0
CLOSE_POLICY_VIOLATION = 1008
_ADMISSION_LOG_EVERY = 60.0
_OPERATION_FRAMES = frozenset(
    {"inventory", "operation_accepted", "operation_rejected", "operation_result"}
)
_BACKUP_FRAMES = frozenset({"progress", "log_lines", "backup_step_event"})
_RETRIED_FRAMES = frozenset({"operation_accepted", "operation_rejected", "operation_result"})
"""Frames the agent sends once per connection: handled again after an error."""
_admission_log = {"last": float("-inf")}


def _text(value: str, field: str) -> str | None:
    value = protocol.clean_text(value, _TEXT_LIMITS[field])
    return value or None


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def _frame_operation(frame: pb.Frame) -> UUID | None:
    """The operation a frame is about (None: none, or not an id)."""
    body = frame.WhichOneof("body")
    text = getattr(getattr(frame, body), "operation_id", "") if body else ""
    try:
        return UUID(str(text))
    except ValueError:
        return None


class _Closed(Exception):
    """The connection ended (closed by either side)."""


class _Window:
    """Frames and bytes received in the last :data:`FRAME_WINDOW_SECONDS`."""

    def __init__(self) -> None:
        self._arrivals: deque[tuple[float, int]] = deque()
        self._bytes = 0

    def add(self, size: int) -> bool:
        """Count a frame of ``size`` bytes; False when a limit is exceeded."""
        mono = time.monotonic()
        while self._arrivals and self._arrivals[0][0] <= mono - FRAME_WINDOW_SECONDS:
            self._bytes -= self._arrivals.popleft()[1]
        self._arrivals.append((mono, size))
        self._bytes += size
        return len(self._arrivals) <= MAX_FRAMES_PER_WINDOW and self._bytes <= MAX_BYTES_PER_WINDOW


async def _receive_frame(
    conn: Connection, window: _Window | None = None, max_bytes: int = protocol.MAX_FRAME_BYTES
) -> pb.Frame:
    """Next frame; closes the connection and raises :class:`_Closed` on a protocol error, a
    frame over ``max_bytes`` or when the ``window`` limits are exceeded."""
    message = await conn.next_message()
    if message is None:
        raise _Closed
    data = message.get("bytes")
    if window is not None:
        size = len(data) if data is not None else len(message.get("text") or "")
        if not window.add(size):
            log.warning("node %s sends too much: closing its connection", conn.node_name)
            await conn.close(CLOSE_POLICY_VIOLATION, "too many frames")
            raise _Closed
    if data is None:
        await conn.close(protocol.CLOSE_UNSUPPORTED_DATA, "binary frames only")
        raise _Closed
    if len(data) > max_bytes:
        await conn.close(protocol.CLOSE_TOO_BIG, "frame too large")
        raise _Closed
    try:
        return protocol.decode(data)
    except protocol.ProtocolError as err:
        await conn.close(protocol.CLOSE_PROTOCOL_ERROR, str(err))
        raise _Closed from None


def _log_admission_refused(fingerprint: str | None) -> None:
    now = time.monotonic()
    if now - _admission_log["last"] < _ADMISSION_LOG_EVERY:
        return
    _admission_log["last"] = now
    log.warning(
        "channel connection refused: too many connections open (certificate %s...)",
        (fingerprint or "none")[:16],
    )


class ChannelSession:
    """Runs one connection; see the module docstring."""

    def __init__(self, websocket: WebSocket, runtime: Runtime, fingerprint: str | None) -> None:
        self.websocket = websocket
        self.runtime = runtime
        self.fingerprint = fingerprint
        self.hub = runtime.channels
        self._window = _Window()
        self._admission = fingerprint or ""
        self._settled = False
        self._last_seen_written: datetime | None = None
        self._last_heartbeat_written: datetime | None = None

    async def run(self) -> None:
        task = asyncio.current_task()
        if task is not None:
            self.hub.track(task)
        if not self.hub.admit(self._admission):
            _log_admission_refused(self.fingerprint)
            # Closing before accept makes the server answer the handshake with 403.
            await self.websocket.close(protocol.CLOSE_TRY_AGAIN_LATER)
            return
        try:
            await self._run()
        finally:
            self.hub.leave(self._admission, settled=self._settled)

    async def _run(self) -> None:
        await self.websocket.accept()
        async with read_session(self.runtime.session_factory) as db:
            found = await identity.identify(db, self.fingerprint, utcnow())
            await db.commit()
        if isinstance(found, identity.Refusal):
            await self._refuse_raw(found.reason, found.detail, protocol.CLOSE_REFUSED)
            return
        conn = Connection(
            websocket=self.websocket,
            node_id=found.node_id,
            node_name=found.node_name,
            certificate_id=found.certificate_id,
            certificate_not_after=found.certificate_not_after,
        )
        try:
            await self._serve(conn)
        except _Closed:
            pass
        except ConnectionClosedError:
            await conn.close(protocol.CLOSE_GOING_AWAY)
        finally:
            await self._finish(conn)

    async def _refuse_raw(self, reason: pb.RefusedReason, detail: str, code: int) -> None:
        conn = Connection(
            websocket=self.websocket, node_id=UUID(int=0), node_name="", certificate_id=UUID(int=0)
        )
        await conn.close(code, detail, protocol.refused(reason, detail))

    async def _hello(self, conn: Connection) -> pb.Hello:
        try:
            async with asyncio.timeout(protocol.HELLO_TIMEOUT.total_seconds()):
                frame = await _receive_frame(conn, max_bytes=protocol.MAX_HELLO_BYTES)
        except TimeoutError:
            await conn.close(protocol.CLOSE_HELLO_TIMEOUT, "Hello expected within 10 seconds")
            raise _Closed from None
        if frame.WhichOneof("body") != "hello":
            await conn.close(protocol.CLOSE_PROTOCOL_ERROR, "the first frame must be Hello")
            raise _Closed
        return frame.hello

    async def _serve(self, conn: Connection) -> None:
        hello = await self._hello(conn)
        offered = protocol.sane_versions(hello.protocol_versions)
        version = protocol.negotiate(offered)
        now = utcnow()
        conn.last_frame_at = now
        if version is None:
            await self._update_node(conn, hello, None, now, offered=offered)
            detail = protocol.version_refusal_detail(offered)
            log.warning("node %s refused: %s", conn.node_name, detail)
            await conn.close(
                protocol.CLOSE_PROTOCOL_VERSION,
                "protocol version",
                protocol.refused(pb.REFUSED_REASON_PROTOCOL_VERSION, detail),
            )
            raise _Closed
        conn.protocol_version = version
        async with self.hub.node_lock(conn.node_id):
            # Re-read the node under the lock: a revocation committed meanwhile wins.
            refusal = await self._update_node(conn, hello, version, now, connect=True)
            if refusal is not None:
                await conn.close(
                    protocol.CLOSE_REFUSED,
                    refusal.detail,
                    protocol.refused(refusal.reason, refusal.detail),
                )
                raise _Closed
            registered_at = utcnow()
            old = self.hub.register(conn)
            self.hub.settle(self._admission)
            self._settled = True
        if old is not None:
            log.info("node %s reconnected: closing its previous connection", conn.node_name)
            # The old connection's _finish sees a newer one and leaves the node alone; the
            # operations sent on it are lost with it (the agent drops them), so they end here,
            # before the welcome lets the agent ask for new ones.
            if self.runtime.ops is not None:
                try:
                    await self.runtime.ops.on_disconnect(conn.node_id, before=registered_at)
                except Exception:
                    log.exception("could not end the operations of node %s", conn.node_name)
            detail = "a newer connection of this node replaced this one"
            await old.close(
                protocol.CLOSE_SUPERSEDED,
                "superseded",
                protocol.refused(pb.REFUSED_REASON_SUPERSEDED, detail),
            )
        if self.runtime.portainer is not None:
            # Check the node's Portainer link (engine ID) now, not at the next periodic run.
            # Triggered before Welcome: once the agent sees Welcome, the run is pending.
            self.runtime.portainer.trigger()
        log_acks = (
            await self.runtime.backups.log_acks(conn.node_id)
            if self.runtime.backups is not None
            else {}
        )
        if self.runtime.restores is not None:
            log_acks.update(await self.runtime.restores.log_acks(conn.node_id))
        if self.runtime.migrations is not None:
            log_acks.update(await self.runtime.migrations.log_acks(conn.node_id))
        if self.runtime.restore_tests is not None:
            log_acks.update(await self.runtime.restore_tests.log_acks(conn.node_id))
        if self.runtime.agent_updates is not None:
            log_acks.update(await self.runtime.agent_updates.log_acks(conn.node_id))
        await conn.send(
            pb.Frame(
                welcome=pb.Welcome(
                    protocol_version=version,
                    central_time_unix_ms=_ms(utcnow()),
                    node_id=str(conn.node_id),
                    log_acks=log_acks,
                )
            )
        )
        log.info(
            "node %s connected (agent %s, protocol %d)",
            conn.node_name,
            hello.agent_version or "?",
            version,
        )
        while True:
            frame = await _receive_frame(conn, self._window)
            await self._handle(conn, frame)

    async def _update_node(
        self,
        conn: Connection,
        hello: pb.Hello,
        version: int | None,
        now: datetime,
        *,
        connect: bool = False,
        offered: list[int] | None = None,
    ) -> identity.Refusal | None:
        """Store what Hello says; with ``connect`` also check the connection's certificate
        again, activate it if it is still pending, and mark the node connected. A refusal
        (nothing written) when the node is no longer active or the certificate neither active
        nor pending (or expired)."""
        async with self.runtime.session_factory() as db:
            node = await db.get(Node, conn.node_id)
            if node is None or node.deleted_at is not None:
                return identity.UNKNOWN
            if node.status != NodeStatus.ACTIVE.value:
                return identity.REVOKED
            activate = False
            if connect:
                # The certificate may have changed since identification: renewed (activated by
                # CertificateInstalled on the previous connection, or superseded by a newer
                # one) or revoked. Its current status decides.
                cert = await db.get(Certificate, conn.certificate_id)
                if cert is None or cert.status not in (
                    CertificateStatus.ACTIVE.value,
                    CertificateStatus.PENDING.value,
                ):
                    return identity.REPLACED
                if cert.not_after <= now:
                    return identity.EXPIRED
                activate = cert.status == CertificateStatus.PENDING.value
            if activate:
                if not await identity.activate(db, node, conn.certificate_id, now):
                    await db.rollback()
                    return identity.REPLACED
                log.info("node %s connected with its renewed certificate", node.name)
            node.agent_version = _text(hello.agent_version, "agent_version")
            if version is not None:
                node.protocol_version = version
            elif offered:
                node.protocol_version = max(offered)
            for name in ("docker_version", "docker_api_version", "docker_engine_id"):
                value = _text(getattr(hello, name), name)
                if value is not None:
                    setattr(node, name, value)
            arch = _text(hello.architecture, "architecture")
            if arch is not None:
                node.architecture = arch
            # Phase 2 (P3): the operation types the agent runs; none from an older agent.
            types = sorted(
                {t for t in (protocol.clean_text(x, 32) for x in hello.operation_types[:128]) if t}
            )
            node.agent_operation_types = types or None
            node.last_seen_at = now
            if connect:
                node.connected = True
            await db.commit()
        self._last_seen_written = now
        return None

    async def _handle(self, conn: Connection, frame: pb.Frame) -> None:
        """:meth:`_dispatch`, with an error contained to the frame (:mod:`.contain`)."""
        try:
            await self._dispatch(conn, frame)
        except (_Closed, ConnectionClosedError):
            raise
        except Exception as err:
            body = str(frame.WhichOneof("body"))
            op_id = _frame_operation(frame)
            what = f"{body} of operation {op_id}" if op_id is not None else body
            log.error("node %s: %s not handled: %s", conn.node_name, what, contain.describe(err))
            ops = self.runtime.ops
            if op_id is None or ops is None or body not in _RETRIED_FRAMES:
                return
            give_up = (
                partial(ops.outcome_unknown, conn.node_id, op_id)
                if body == "operation_result"
                else None
            )
            if contain.retry(
                self.hub, conn, what, partial(self._operation_frame, conn, frame), give_up=give_up
            ):
                return
            log.error("node %s: too many frames wait for a retry", conn.node_name)
            if give_up is not None:
                try:
                    await give_up()
                except Exception as err2:
                    log.error("node %s: %s: %s", conn.node_name, what, contain.describe(err2))

    async def _dispatch(self, conn: Connection, frame: pb.Frame) -> None:
        now = utcnow()
        conn.last_frame_at = now
        body = frame.WhichOneof("body")
        if body == "heartbeat":
            await self._heartbeat(conn, frame.heartbeat, now)
            return
        try:
            await self._touch(conn.node_id, now)
        except Exception as err:  # the frame itself is still handled
            log.error(
                "node %s: last frame time not stored: %s", conn.node_name, contain.describe(err)
            )
        if body == "certificate_renewal_request":
            await self._renewal_request(conn, frame.certificate_renewal_request.csr_pem, now)
        elif body == "certificate_installed":
            await self._installed(conn, frame.certificate_installed.serial, now)
        elif body == "resync":
            log.debug("node %s resync: %d entries", conn.node_name, len(frame.resync.entries))
            await self._resync(conn, frame.resync)
        elif self.runtime.backups is not None and body in _BACKUP_FRAMES:
            backups = self.runtime.backups
            restores = self.runtime.restores
            if body == "progress":
                await backups.on_progress(conn, frame.progress)
                if restores is not None:
                    await restores.on_progress(conn, frame.progress)
                if self.runtime.migrations is not None:
                    await self.runtime.migrations.on_progress(conn, frame.progress)
                if self.runtime.restore_tests is not None:
                    await self.runtime.restore_tests.on_progress(conn, frame.progress)
                if self.runtime.agent_updates is not None:
                    await self.runtime.agent_updates.on_progress(conn, frame.progress)
            elif body == "log_lines":
                await backups.on_logs(conn, frame.log_lines)
                if restores is not None:
                    await restores.on_logs(conn, frame.log_lines)
                if self.runtime.migrations is not None:
                    await self.runtime.migrations.on_logs(conn, frame.log_lines)
                if self.runtime.restore_tests is not None:
                    await self.runtime.restore_tests.on_logs(conn, frame.log_lines)
                if self.runtime.agent_updates is not None:
                    await self.runtime.agent_updates.on_logs(conn, frame.log_lines)
            else:
                await backups.on_step(conn, frame.backup_step_event)
        elif body in (
            "hello",
            "welcome",
            "refused",
            "operation",
            "cancel",
            "new_certificate",
            "log_ack",
            "backup_result_ack",
        ):
            await conn.close(protocol.CLOSE_PROTOCOL_ERROR, f"unexpected frame {body}")
            raise _Closed
        elif self.runtime.ops is not None and body in _OPERATION_FRAMES:
            await self._operation_frame(conn, frame)
        else:
            log.debug("node %s sent %s; not handled yet", conn.node_name, body)

    async def _operation_frame(self, conn: Connection, frame: pb.Frame) -> None:
        ops = self.runtime.ops
        if ops is None:
            return
        body = frame.WhichOneof("body")
        if body == "inventory":
            await ops.on_inventory(conn, frame.inventory)
        elif body == "operation_accepted":
            await ops.on_accepted(conn, frame.operation_accepted)
        elif body == "operation_rejected":
            await ops.on_rejected(conn, frame.operation_rejected)
        else:
            await ops.on_result(conn, frame.operation_result)

    async def _resync(self, conn: Connection, msg: pb.Resync) -> None:
        """Each service reads the Resync on its own: until it has, it sends nothing to the
        node, so one that failed tries again (one bad entry is contained in the service)."""
        runtime = self.runtime
        for name, service in (
            ("backups", runtime.backups),
            ("restores", runtime.restores),
            ("migrations", runtime.migrations),
            ("restore tests", runtime.restore_tests),
            ("agent updates", runtime.agent_updates),
        ):
            if service is None:
                continue
            try:
                await service.on_resync(conn, msg)
            except ConnectionClosedError:
                raise
            except Exception as err:
                what = f"resync ({name})"
                log.error(
                    "node %s: %s not handled: %s", conn.node_name, what, contain.describe(err)
                )
                contain.retry(self.hub, conn, what, partial(service.on_resync, conn, msg))

    async def _touch(self, node_id: UUID, now: datetime) -> None:
        """Write ``last_seen_at`` if the stored value is older than :data:`LAST_SEEN_FLUSH`."""
        last = self._last_seen_written
        if last is not None and now - last < LAST_SEEN_FLUSH:
            return
        async with self.runtime.session_factory() as db:
            await db.execute(update(Node).where(Node.id == node_id).values(last_seen_at=now))
            await db.commit()
        self._last_seen_written = now

    async def _heartbeat(self, conn: Connection, beat: pb.Heartbeat, now: datetime) -> None:
        last = self._last_heartbeat_written
        if last is not None and now - last < HEARTBEAT_MIN_GAP:
            return  # faster than the agent's 30 s: only the in-memory time counts
        self._last_heartbeat_written = now
        self._last_seen_written = now
        skew: int | None = None
        if beat.agent_time_unix_ms:
            skew = beat.agent_time_unix_ms - _ms(now)
        async with self.runtime.session_factory() as db:
            node = await db.get(Node, conn.node_id)
            if node is None:
                return
            node.last_seen_at = now
            if beat.HasField("docker"):
                node.docker_reachable = beat.docker.reachable
                node.docker_error = (
                    None if beat.docker.reachable else _text(beat.docker.error, "docker_error")
                )
                version = _text(beat.docker.docker_version, "docker_version")
                if version is not None:
                    node.docker_version = version
            if skew is not None:
                limit = protocol.CLOCK_SKEW_LIMIT.total_seconds() * 1000
                was_bad = node.clock_skew_ms is not None and abs(node.clock_skew_ms) > limit
                if abs(skew) > limit and not was_bad:
                    log.warning(
                        "clock of node %s differs from the central's by %.0f s; certificates "
                        "depend on correct clocks: synchronise it (NTP)",
                        conn.node_name,
                        skew / 1000,
                    )
                node.clock_skew_ms = skew
            await db.commit()

    async def _renewal_request(self, conn: Connection, csr_pem: str, now: datetime) -> None:
        keys = self.runtime.keys
        if keys is None:
            return
        if not self.hub.renewal_attempt(conn.node_id, now, await self._renewal_interval(conn)):
            log.debug("node %s: renewal request ignored (too soon)", conn.node_name)
            return
        async with self.runtime.session_factory() as db:
            ca = await pki.load_ca(db, keys.db_secrets)
            if ca is None:
                return
            reply = await renewal.issue(db, ca, conn.node_id, conn.certificate_id, csr_pem, now)
            await db.commit()
        if reply is not None:
            await conn.send(pb.Frame(new_certificate=reply))

    async def _renewal_interval(self, conn: Connection) -> timedelta:
        async with self.runtime.session_factory() as db:
            cert = await db.get(Certificate, conn.certificate_id)
        if cert is None:
            return renewal.MIN_INTERVAL_MAX
        return renewal.min_interval(cert.not_after - cert.not_before)

    async def _installed(self, conn: Connection, serial: str, now: datetime) -> None:
        async with self.hub.node_lock(conn.node_id), self.runtime.session_factory() as db:
            done = await renewal.install(db, conn.node_id, serial, now)
            await db.commit()
        if done:
            log.info("node %s installed its renewed certificate; reconnecting", conn.node_name)
            await conn.close(protocol.CLOSE_NORMAL, "certificate renewed; reconnect")
            raise _Closed

    async def _finish(self, conn: Connection) -> None:
        """Forget the connection; mark the node disconnected unless a newer connection took
        over. The database write runs in its own task, shielded: it completes even when the
        handler is cancelled (server shutdown, client gone)."""
        conn.end()
        if not self.hub.unregister(conn):
            return
        log.info("node %s disconnected", conn.node_name)
        if self.runtime.ops is not None:
            self.runtime.ops.spawn(self.runtime.ops.on_disconnect(conn.node_id))
        if self.runtime.backups is not None:
            self.runtime.backups.spawn(self.runtime.backups.on_disconnect(conn.node_id))
        if self.runtime.restores is not None:
            self.runtime.restores.spawn(self.runtime.restores.on_disconnect(conn.node_id))
        if self.runtime.migrations is not None:
            self.runtime.migrations.spawn(self.runtime.migrations.on_disconnect(conn.node_id))
        if self.runtime.restore_tests is not None:
            self.runtime.restore_tests.spawn(self.runtime.restore_tests.on_disconnect(conn.node_id))
        if self.runtime.agent_updates is not None:
            self.runtime.agent_updates.spawn(self.runtime.agent_updates.on_disconnect(conn.node_id))
        task = asyncio.ensure_future(self._mark_disconnected(conn))
        self.hub.track(task)
        await asyncio.shield(task)

    async def _mark_disconnected(self, conn: Connection) -> None:
        async with self.hub.node_lock(conn.node_id):
            if self.hub.get(conn.node_id) is not None:
                return  # a newer connection is current: its state stands
            try:
                async with self.runtime.session_factory() as db:
                    await db.execute(
                        update(Node)
                        .where(Node.id == conn.node_id)
                        .values(connected=False, last_seen_at=conn.last_frame_at)
                    )
                    await db.commit()
            except Exception:
                log.exception("could not mark node %s disconnected", conn.node_name)
