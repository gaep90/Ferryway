"""Reads the content of a copy with restic on the central: one folder at a time (``ls``), one file
or folder at a time (``dump``). Only what is inside an item of the copy's manifest can be reached,
never the metadata snapshot. Tickets live in memory."""

import asyncio
import contextlib
import posixpath
import secrets
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import subprocesses
from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import Destination, Repository
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy
from ferryway_central.destinations.locks import LOCKS, RepositoryBusyError
from ferryway_central.maintenance import restic as mr
from ferryway_central.restoretest.compare import expected_items
from ferryway_central.runtime import Runtime
from ferryway_central.stacks.errors import StackError

IDLE = timedelta(minutes=15)
LONGEST = timedelta(hours=1)
MAX_ENTRIES = 5000
MAX_DOWNLOADS = 2
LIST_TIMEOUT = 120.0
SILENCE = 300.0
"""Seconds without a byte from restic before a download is given up."""
CHUNK = 256 * 1024
VOLUMES, BINDS = "/data/volumes/", "/data/binds"
"""Where the agent puts volumes and bind folders in a snapshot (agent/internal/backup)."""
KINDS = ("dir", "file", "symlink")


@dataclass
class Ticket:
    user_id: UUID
    copy_id: UUID
    opened: datetime
    used: datetime


@dataclass(frozen=True)
class Item:
    kind: str
    name: str
    path: str


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str
    path: str
    size: int | None
    modified: datetime | None


@dataclass(frozen=True)
class Target:
    repository_id: UUID
    snapshot: str
    items: list[Item]


class CutError(RuntimeError):
    """restic stopped halfway through a download: the connection must not end well."""


def items_of(manifest: dict[str, Any] | None) -> list[Item]:
    return [
        Item(e.kind, e.source, (VOLUMES if e.kind == "volume" else BINDS) + e.source)
        for e in expected_items(manifest)
    ]


def allowed(path: str, items: list[Item]) -> bool:
    """``path`` is an item of the copy or inside one, written in one way only."""
    if "\x00" in path or not path.startswith("/") or posixpath.normpath(path) != path:
        return False
    return any(path == i.path or path.startswith(i.path.rstrip("/") + "/") for i in items)


def _entry(node: dict[str, Any]) -> Entry:
    kind, size = str(node.get("type", "")), node.get("size")
    modified = None
    with contextlib.suppress(ValueError):
        modified = datetime.fromisoformat(str(node.get("mtime", "")))
    return Entry(
        name=str(node.get("name", "")),
        kind=kind if kind in KINDS else "other",
        path=str(node.get("path", "")),
        size=(size if isinstance(size, int) else 0) if kind == "file" else None,
        modified=modified,
    )


class CopyBrowser:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self._tickets: dict[str, Ticket] = {}
        self._downloads = 0

    @property
    def access(self) -> mr.ResticAccess:
        return self.runtime.maintenance_access or mr.DestinationAccess(self.runtime)

    # --- tickets ----------------------------------------------------------------------------

    def issue(self, user_id: UUID, copy_id: UUID) -> str:
        now = utcnow()
        self._tickets = {k: t for k, t in self._tickets.items() if self._valid(t, now)}
        token = secrets.token_urlsafe(32)
        self._tickets[token] = Ticket(user_id, copy_id, now, now)
        return token

    @staticmethod
    def _valid(ticket: Ticket, now: datetime) -> bool:
        return now - ticket.used < IDLE and now - ticket.opened < LONGEST

    def use(self, token: str, user_id: UUID, copy_id: UUID) -> None:
        ticket, now = self._tickets.get(token), utcnow()
        if (
            ticket is None
            or (ticket.user_id, ticket.copy_id) != (user_id, copy_id)
            or not self._valid(ticket, now)
        ):
            raise StackError("open the copy again", code="browse_expired", status=403)
        ticket.used = now

    # --- what is there ----------------------------------------------------------------------

    async def target(self, db: AsyncSession, copy_id: UUID) -> Target:
        copy = await db.get(BackupCopy, copy_id)
        if copy is None or copy.status not in LIVE_COPY_STATES or copy.hot:
            raise StackError("copy not found", status=404, code="not_found")
        items = [] if copy.definition_only else items_of(copy.manifest)
        if not items:
            raise StackError("this copy has no data to browse", code="nothing_to_browse")
        repo = await db.get(Repository, copy.repository_id)
        dest = await db.get(Destination, repo.destination_id) if repo is not None else None
        if dest is None or not dest.enabled:
            raise StackError("the destination of this copy is disabled", code="source_disabled")
        return Target(copy.repository_id, copy.data_snapshot_id, items)

    @asynccontextmanager
    async def _repository(self, target: Target) -> AsyncIterator[mr.Command]:
        async with contextlib.AsyncExitStack() as stack:
            try:
                await stack.enter_async_context(LOCKS.central_writer(target.repository_id))
                cmd = await stack.enter_async_context(self.access.repository(target.repository_id))
            except RepositoryBusyError:
                raise StackError(
                    "the repository is under maintenance; try again later", code="repository_busy"
                ) from None
            except mr.AccessError:
                raise StackError(
                    "the destination cannot be read now", code="source_unreachable"
                ) from None
            yield cmd

    async def _nodes(self, cmd: mr.Command, target: Target, folder: str) -> list[dict[str, Any]]:
        result = await mr.run(cmd, "ls", "--json", target.snapshot, folder, timeout=LIST_TIMEOUT)
        if result.code != 0 or result.timed_out:
            raise StackError("the copy cannot be read now", code="source_unreachable")
        # For a folder that is not there restic prints the snapshot alone and exits 0.
        return [n for n in result.lines() if n.get("message_type", n.get("struct_type")) == "node"]

    async def _stat(self, cmd: mr.Command, target: Target, path: str) -> Entry:
        nodes = await self._nodes(cmd, target, posixpath.dirname(path))
        found = next((n for n in nodes if n.get("path") == path), None)
        if found is None:
            raise StackError("not found in this copy", status=404, code="not_found")
        return _entry(found)

    async def folder(self, target: Target, path: str) -> tuple[list[Entry], bool]:
        """The entries of a folder, folders first, and whether some were left out. A bind of one
        file is an item that is not a folder: it is its only entry."""
        if not allowed(path, target.items):
            raise StackError("not found in this copy", status=404, code="not_found")
        async with self._repository(target) as cmd:
            nodes = await self._nodes(cmd, target, path)
            if not any(n.get("path") == path for n in nodes):
                entry = await self._stat(cmd, target, path)
                return [entry], False
        entries = [_entry(n) for n in nodes if n.get("path") != path]
        entries.sort(key=lambda e: (e.kind != "dir", e.name.casefold(), e.name))
        return entries[:MAX_ENTRIES], len(entries) > MAX_ENTRIES

    # --- download ---------------------------------------------------------------------------

    async def download(
        self, target: Target, path: str
    ) -> tuple[Entry, bytes, AsyncGenerator[bytes]]:
        """The entry, the first bytes and the rest. The caller closes the generator: it holds the
        repository and the restic process."""
        if not allowed(path, target.items):
            raise StackError("not found in this copy", status=404, code="not_found")
        if self._downloads >= MAX_DOWNLOADS:
            raise StackError("two downloads are already running", code="downloads_busy")
        self._downloads += 1  # given back by the generator, which starts here
        found: list[Entry] = []
        stream = self._dump(target, path, found)
        try:
            first = await anext(stream)
        except StopAsyncIteration:
            first = b""  # an empty file
        except BaseException:
            await stream.aclose()
            raise
        return found[0], first, stream

    async def _dump(self, target: Target, path: str, found: list[Entry]) -> AsyncGenerator[bytes]:
        try:
            async with self._repository(target) as cmd:
                entry = await self._stat(cmd, target, path)
                if entry.kind not in ("file", "dir"):
                    raise StackError(
                        "only files and folders can be downloaded", code="not_downloadable"
                    )
                found.append(entry)
                archive = ("--archive", "zip") if entry.kind == "dir" else ()
                proc = await subprocesses.start(
                    cmd.program,
                    *cmd.prefix,
                    "dump",
                    *archive,
                    target.snapshot,
                    path,
                    env=dict(cmd.env),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
                assert proc.stdout is not None
                try:
                    sent = 0
                    while chunk := await asyncio.wait_for(proc.stdout.read(CHUNK), SILENCE):
                        sent += len(chunk)
                        yield chunk
                    if await asyncio.wait_for(proc.wait(), SILENCE) != 0:
                        if not sent:
                            raise StackError(
                                "the copy cannot be read now", code="source_unreachable"
                            )
                        raise CutError("restic stopped before the end of a download")
                finally:
                    if proc.returncode is None:
                        await subprocesses.kill(proc, group=True)
        finally:
            self._downloads -= 1
