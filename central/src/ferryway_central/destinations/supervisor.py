"""Supervision of the ``rclone serve restic --append-only`` processes, one per enabled
destination (specification: the central runs the rclone processes; owner decision of 10 Dec).

- Command: ``rclone --config "" serve restic --append-only --addr unix://<dir>/<id>.sock
  --use-json-log -v DEST:<root>/repos``, environment from :mod:`.rclone` (credentials only
  there). The internal proxy reaches the socket on a volume shared with the same user id; no
  TCP port is opened. The process serves ``<root>/repos`` only: the catalog folder next to it
  is unreachable, also with ``..`` tricks (check D3).
- Before every start the socket file is removed: after a SIGKILL or a crash it stays and the new
  process exits with "bind: address already in use" (D2). A SIGTERM removes it.
- Ready when an HTTP request over the socket gets any answer (``HEAD /<random>/config``
  answers 404; D2). No answer within :data:`READY_TIMEOUT`: the process is killed and counts
  as down (restart with backoff, ``failing`` after :data:`FAILING_AFTER`).
- Restart on exit with backoff 1 s to 60 s (full jitter), reset after 60 s up. Down for
  :data:`FAILING_AFTER`: the destination becomes ``failing`` (no own alert event: the
  backups and catalog copies that use it raise theirs); up again: ``ok``.
- rclone's log lines go to the logger ``rclone.<destination name>``, secrets replaced by
  ``***``; they hold object paths and server errors, never the environment.
- Stop: SIGTERM, 10 s, then SIGKILL.
- Free space: ``rclone about`` at the first housekeeping round after startup, then every
  :data:`SPACE_EVERY` (and after each successful test); a failed read keeps the last values.

A restart fails every backup in flight on that destination (D2: append-only refuses the
retried upload), so changes to a destination in use are refused by the API.

A readiness event never erases a newer test result: the process notes how many tests the API
had recorded before it probes the socket, and the "up" state is dropped when a test was stored
since (:meth:`RcloneSupervisor.recording_test` and the state hook share one lock).
"""

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import secrets
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from ferryway_central import subprocesses
from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import Destination, DestinationStatus
from ferryway_central.destinations import grants, kinds, probe, rclone, store
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

BACKOFF_MIN = 1.0
BACKOFF_MAX = 60.0
RESET_AFTER = 60.0
FAILING_AFTER = 300.0
STOP_GRACE = 10.0
READY_TIMEOUT = 30.0
LOG_LINE_LIMIT = 1024 * 1024
SPACE_EVERY = timedelta(hours=6)
HOUSEKEEPING_EVERY = timedelta(minutes=1)
_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}
_LOGGER_NAME = re.compile(r"[^A-Za-z0-9_-]")


def serve_args(socket_path: Path, r: rclone.Remote) -> list[str]:
    return [
        "--config",
        "",
        "serve",
        "restic",
        "--append-only",
        "--addr",
        f"unix://{socket_path}",
        "--use-json-log",
        "-v",
        r.repos,
    ]


async def socket_answers(path: Path, timeout: float = 2.0) -> bool:
    """True when an HTTP request over the unix socket gets any status line."""
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(str(path))
            try:
                writer.write(
                    f"HEAD /{secrets.token_hex(8)}/config HTTP/1.1\r\nHost: rclone\r\n"
                    "Connection: close\r\n\r\n".encode("ascii")
                )
                await writer.drain()
                line = await reader.readline()
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
    except (OSError, TimeoutError):
        return False
    return line.startswith(b"HTTP/")


StateHook = Callable[[UUID, bool, str | None, int | None], Awaitable[None]]
"""``(destination id, up, error, tests seen)``: ``tests seen`` is the API's test count noted
before readiness was observed (None: apply unconditionally)."""


class RcloneProcess:
    """One supervised ``rclone serve restic`` (see the module docstring)."""

    def __init__(
        self,
        tools: rclone.Tools,
        destination_id: UUID,
        name: str,
        settings: kinds.Settings,
        on_state: StateHook,
        tests_seen: Callable[[UUID], int] | None = None,
    ) -> None:
        self.tools = tools
        self.id = destination_id
        self.name = name
        self.settings = settings
        self.on_state = on_state
        self.tests_seen = tests_seen
        self.socket = tools.socket(destination_id)
        self.up = False
        self.restarts = 0
        self.last_error: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stopping = False
        self._task: asyncio.Task[None] | None = None
        self._failing_reported = False
        self.log = logging.getLogger("rclone." + _LOGGER_NAME.sub("_", name)[:64])

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"rclone-{self.id}")

    def _clear_socket(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.socket.unlink()

    async def _pump(self, stream: asyncio.StreamReader, hidden: list[str]) -> list[str]:
        """Forward log lines; returns the last few (redacted) for the error message."""
        tail: list[str] = []
        while True:
            try:
                raw = await stream.readline()
            except ValueError:  # a line over the limit: dropped, the stream keeps draining
                self.log.warning("rclone log line too long, skipped")
                continue
            if not raw:
                return tail
            text = rclone.redact(raw.decode("utf-8", "replace").strip(), hidden)
            if not text:
                continue
            level, message = logging.INFO, text
            with contextlib.suppress(ValueError, AttributeError):
                data = json.loads(text)
                level = _LEVELS.get(str(data.get("level", "info")).lower(), logging.INFO)
                message = str(data.get("msg", text))
            self.log.log(level, "%s", message[:2000])
            if level >= logging.ERROR:
                tail = [*tail, message[:300]][-3:]

    async def _wait_ready(self) -> None:
        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline:
            if self._proc is None or self._proc.returncode is not None:
                return
            # Noted before the probe: a test stored while or after rclone answers is newer.
            seen = self.tests_seen(self.id) if self.tests_seen is not None else None
            if await socket_answers(self.socket):
                self.up = True
                self._failing_reported = False
                log.info("rclone for destination %s is ready", self.name)
                try:
                    await self.on_state(self.id, True, None, seen)
                except Exception:
                    log.exception("could not record the state of destination %s", self.name)
                return
            await asyncio.sleep(0.2)
        log.warning("rclone for destination %s did not answer in time; restarting", self.name)
        self.last_error = "rclone did not answer in time"
        self._kill()

    def _kill(self) -> None:
        """SIGKILL to the child's process group (it runs in its own session)."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    async def _attempt(self) -> list[str]:
        """Start rclone once and wait for it to exit; the last error lines."""
        self.socket.parent.mkdir(parents=True, exist_ok=True)
        self._clear_socket()
        with rclone.remote(self.tools, self.settings, ca_name=self.id) as r:
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    str(self.tools.rclone),
                    *serve_args(self.socket, r),
                    env=r.env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    limit=LOG_LINE_LIMIT,
                )
            except (FileNotFoundError, PermissionError):
                self._proc = None
                return ["rclone program not found"]
            assert self._proc.stderr is not None
            self.last_error = None
            pump = asyncio.create_task(self._pump(self._proc.stderr, r.hidden))
            ready = asyncio.create_task(self._wait_ready())
            try:
                code = await self._proc.wait()
            except asyncio.CancelledError:  # stop() raced the start: never leave rclone behind
                ready.cancel()
                pump.cancel()
                await subprocesses.kill(self._proc, group=True)
                raise
            ready.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ready
            tail = await pump
            if self.last_error and not tail:
                tail = [self.last_error]
            if not self._stopping:
                log.warning("rclone for destination %s exited with code %s", self.name, code)
            return tail

    async def _run(self) -> None:
        backoff = BACKOFF_MIN
        down_since: float | None = None
        while not self._stopping:
            started = time.monotonic()
            try:
                tail = await self._attempt()
            except Exception as err:  # never let the supervision task die
                log.exception("could not run rclone for destination %s", self.name)
                tail = [f"could not start rclone ({type(err).__name__})"]
            was_up = self.up
            self.up = False
            if self._stopping:
                break
            self.restarts += 1
            self.last_error = tail[-1] if tail else "rclone exited"
            now = time.monotonic()
            if now - started >= RESET_AFTER:
                backoff = BACKOFF_MIN
            if was_up:
                down_since = now
            elif down_since is None:
                down_since = started
            if not self._failing_reported and now - down_since >= FAILING_AFTER:
                self._failing_reported = True
                # No own alert event (specification): backups to it fail with
                # destination_unreachable and raise "backup failed"; the catalog copy to it
                # raises "catalog copy failed".
                try:
                    await self.on_state(self.id, False, self.last_error, None)
                except Exception:
                    log.exception("could not record the state of destination %s", self.name)
            delay = random.uniform(0, backoff)  # noqa: S311 - jitter, not a secret
            backoff = min(backoff * 2, BACKOFF_MAX)
            await asyncio.sleep(delay)

    async def stop(self) -> None:
        self._stopping = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), STOP_GRACE)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._clear_socket()
        self.tools.ca_file(self.id).unlink(missing_ok=True)
        self.up = False


class RcloneSupervisor:
    """All the rclone processes of the central (``runtime.destinations``)."""

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.tools = rclone.Tools.of(runtime.settings)
        self.processes: dict[UUID, RcloneProcess] = {}
        self._lock = asyncio.Lock()
        self.versions: dict[str, str | None] = {}
        self._state_lock = asyncio.Lock()
        self._tests: dict[UUID, int] = {}

    def tests_recorded(self, destination_id: UUID) -> int:
        """How many test results the API stored for the destination since startup."""
        return self._tests.get(destination_id, 0)

    @contextlib.asynccontextmanager
    async def recording_test(self, destination_id: UUID) -> AsyncIterator[None]:
        """Held by the API while it stores a test result (up to the commit): a readiness
        event observed before it then leaves the result in place."""
        async with self._state_lock:
            self._tests[destination_id] = self._tests.get(destination_id, 0) + 1
            yield

    async def _set_state(
        self, destination_id: UUID, up: bool, error: str | None, seen: int | None = None
    ) -> None:
        async with self._state_lock:
            if up and seen is not None and self.tests_recorded(destination_id) != seen:
                log.info(
                    "destination %s: a test result newer than rclone's readiness is kept",
                    destination_id,
                )
                return
            await self._write_state(destination_id, up, error)

    async def _write_state(self, destination_id: UUID, up: bool, error: str | None) -> None:
        async with self.runtime.session_factory() as db:
            row = await db.get(Destination, destination_id)
            if row is None or not row.enabled:
                return
            target = DestinationStatus.OK.value if up else DestinationStatus.FAILING.value
            if row.status != target:
                row.status = target
                row.status_since = utcnow()
                log.log(
                    logging.INFO if up else logging.WARNING,
                    "destination %s is now %s",
                    row.name,
                    target,
                )
            row.last_error = None if up else (error or "rclone is not running")[:512]
            await db.commit()

    async def start(self) -> None:
        """Start a process for every enabled destination (central startup step 3)."""
        if self.runtime.keys is None:
            return
        async with self.runtime.session_factory() as db:
            ids = list(await db.scalars(select(Destination.id).where(Destination.enabled)))
        for destination_id in ids:
            try:
                await self.apply(destination_id)
            except Exception:
                log.exception("could not start rclone for destination %s", destination_id)

    async def apply(self, destination_id: UUID) -> None:
        """Bring the process of a destination in line with its row: (re)start when enabled,
        stop when disabled or deleted."""
        keys = self.runtime.keys
        assert keys is not None
        async with self._lock:
            current = self.processes.pop(destination_id, None)
            if current is not None:
                await current.stop()
            async with self.runtime.session_factory() as db:
                row = await db.get(Destination, destination_id)
                if row is None or not row.enabled:
                    return
                settings = store.settings_of(keys, row)
                name = row.name
            proc = RcloneProcess(
                self.tools, destination_id, name, settings, self._set_state, self.tests_recorded
            )
            self.processes[destination_id] = proc
            proc.start()

    def state(self, destination_id: UUID) -> str:
        """``running``, ``starting`` (or restarting) or ``stopped``."""
        proc = self.processes.get(destination_id)
        if proc is None:
            return "stopped"
        return "running" if proc.up else "starting"

    async def close(self) -> None:
        async with self._lock:
            procs = list(self.processes.values())
            self.processes.clear()
        await asyncio.gather(*(p.stop() for p in procs), return_exceptions=True)

    async def refresh_space(self, destination_id: UUID) -> None:
        keys = self.runtime.keys
        assert keys is not None
        async with self.runtime.session_factory() as db:
            row = await db.get(Destination, destination_id)
            if row is None or not row.enabled:
                return
            settings = store.settings_of(keys, row)
        with rclone.remote(self.tools, settings) as r:
            space, message = await probe.free_space(self.tools, r)
        if space is None and message != "not reported":
            log.warning("could not read the free space of destination %s", row.name)
            return  # keep the last values
        async with self.runtime.session_factory() as db:
            row = await db.get(Destination, destination_id)
            if row is None:
                return
            set_space(row, space)
            await db.commit()

    async def housekeeping(
        self, every: timedelta = HOUSEKEEPING_EVERY, space_every: timedelta = SPACE_EVERY
    ) -> None:
        """Task: close expired data grants every ``every``, read the free space of every
        running destination every ``space_every``."""
        last_space: float | None = None  # first read at the first round
        while True:
            await asyncio.sleep(every.total_seconds())
            try:
                async with self.runtime.session_factory() as db:
                    expired = await grants.expire(db, utcnow())
                    await db.commit()
                if expired:
                    log.info("%d data grants expired", expired)
            except Exception:
                log.exception("could not close expired data grants")
            every_s = space_every.total_seconds()
            if last_space is not None and time.monotonic() - last_space < every_s:
                continue
            last_space = time.monotonic()
            for destination_id in list(self.processes):
                try:
                    await self.refresh_space(destination_id)
                except Exception:
                    log.exception("could not read the free space of a destination")

    async def tool_versions(self) -> dict[str, str | None]:
        if not self.versions:
            self.versions = {
                "rclone": await rclone.version(self.tools.rclone),
                "restic": await rclone.version(self.tools.restic),
            }
        return self.versions


def set_space(row: Destination, space: probe.Space | None) -> None:
    row.space_at = utcnow()
    row.space_total = space.total if space else None
    row.space_used = space.used if space else None
    row.space_free = space.free if space else None
