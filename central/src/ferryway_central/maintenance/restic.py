"""restic for the central's maintenance: one runner for stack repositories and catalog
repositories.

Unlike the other restic wrappers of the central, :func:`run` returns the exit code with the
standard output: ``check --json`` prints its summary also when it exits 1 (stage 9 check M3).
A command past its timeout gets SIGINT, then SIGKILL 15 s later, on its process group (restic
cleans its lock on SIGINT, https://restic.readthedocs.io/en/stable/075_scripting.html); a
cancelled run is killed at once.

:class:`ResticAccess` is how the runner reaches a target; the default goes through stage 5
(``restic -o rclone.program=... -r rclone:DEST:<root>/repos/<id>`` with the derived password)
and stage 11 (``<root>/catalog`` with the catalog key). Tests plug in local repositories.

The password and the destination credentials travel only in the child's environment; error
text is reduced to one safe line (:func:`safe_line`) before it reaches a log, an operation, an
audit entry or an API answer.
"""

import asyncio
import contextlib
import json
import os
import re
import signal
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

if TYPE_CHECKING:
    from ferryway_central.runtime import Runtime

EXIT_MISSING = 10
EXIT_LOCKED = 11
EXIT_WRONG_PASSWORD = 12
STOP_GRACE = 15.0
"""Seconds between SIGINT and SIGKILL when a command runs past its timeout."""
PROBE_TIMEOUT = 120.0
LIST_TIMEOUT = 600.0
FORGET_TIMEOUT = 600.0
UNLOCK_TIMEOUT = 120.0
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TIMESTAMP = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(\.\d+)? ")
_MAX = 200


class AccessError(Exception):
    """The target cannot be reached at all (no key, unknown destination). ``code`` is stable."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Command:
    """restic bound to one repository: the program, the arguments before the subcommand
    (``-r``, options), the environment (with the password) and the values never shown."""

    program: str
    prefix: list[str]
    env: dict[str, str] = field(repr=False)
    hidden: list[str] = field(repr=False, default_factory=list)


@dataclass
class Result:
    code: int
    out: bytes = field(repr=False)
    err: str = field(repr=False)
    timed_out: bool = False

    def lines(self) -> list[dict[str, Any]]:
        """JSON objects printed one per line on the standard output."""
        found: list[dict[str, Any]] = []
        for raw in self.out.splitlines():
            raw = raw.strip()
            if not raw.startswith(b"{"):
                continue
            try:
                value = json.loads(raw)
            except ValueError:
                continue
            if isinstance(value, dict):
                found.append(value)
        return found


def safe_line(result: Result, hidden: Sequence[str]) -> str:
    """One short line about a failure: never a secret, never a control character."""
    if result.timed_out:
        return "no answer in time"
    if result.code == 127 and not result.err:
        return "restic is not installed on the central"
    lines = [_TIMESTAMP.sub("", line).strip() for line in result.err.splitlines()]
    chosen = ""
    for line in reversed([x for x in lines if x]):
        if line.startswith("{"):
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                message = json.loads(line).get("message")
                if isinstance(message, str):
                    line = message
        chosen = line
        break
    for value in sorted({h for h in hidden if h}, key=len, reverse=True):
        chosen = chosen.replace(value, "***")
    return _CONTROL.sub(" ", chosen)[:_MAX] or f"restic exited with code {result.code}"


async def run(cmd: Command, *args: str, timeout: float) -> Result:
    """Run ``restic <prefix> <args>`` to completion (see the module doc for the timeout)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            cmd.program,
            *cmd.prefix,
            *args,
            env=dict(cmd.env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError):
        return Result(127, b"", "")

    def signal_group(sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)

    task = asyncio.ensure_future(proc.communicate())
    try:
        out, err = await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        signal_group(signal.SIGINT)
        try:
            await asyncio.wait_for(asyncio.shield(task), STOP_GRACE)
        except TimeoutError:
            signal_group(signal.SIGKILL)
            with contextlib.suppress(Exception):
                await task
        return Result(proc.returncode if proc.returncode is not None else -1, b"", "", True)
    except asyncio.CancelledError:
        signal_group(signal.SIGKILL)
        with contextlib.suppress(Exception):
            await task
        raise
    assert proc.returncode is not None
    return Result(proc.returncode, out, err.decode("utf-8", "replace"))


def snapshots_of(result: Result) -> list[dict[str, Any]] | None:
    """The listing of ``snapshots --json``; None when the output is not a JSON list."""
    try:
        value = json.loads(result.out or b"[]")
    except ValueError:
        return None
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, dict)]


class ResticAccess(Protocol):
    def repository(self, repository_id: UUID) -> AbstractAsyncContextManager[Command]:
        """restic on a stack's repository (central access: read, write, delete)."""
        ...

    def catalog(self, destination_id: UUID) -> AbstractAsyncContextManager[Command]:
        """restic on the catalog repository of a destination (stage 11)."""
        ...


class DestinationAccess:
    """The default access: stage 5 destinations and stage 11 catalog locations."""

    def __init__(self, runtime: "Runtime") -> None:
        self.runtime = runtime

    @asynccontextmanager
    async def repository(self, repository_id: UUID) -> AsyncIterator[Command]:
        from ferryway_central.db.models_destinations import Destination, Repository
        from ferryway_central.destinations import repositories
        from ferryway_central.destinations.errors import DestinationError

        async with self.runtime.session_factory() as db:
            repo = await db.get(Repository, repository_id)
            destination = await db.get(Destination, repo.destination_id) if repo else None
        if destination is None:
            raise AccessError("the repository no longer exists", code="not_found")
        try:
            async with repositories.restic_for(self.runtime, destination, repository_id) as r:
                yield Command(
                    str(r.tools.restic),
                    ["-o", f"rclone.program={r.tools.rclone}", "-r", r.url],
                    dict(r.env),
                    list(r.hidden),
                )
        except DestinationError as err:
            raise AccessError(str(err), code=err.code) from None

    @asynccontextmanager
    async def catalog(self, destination_id: UUID) -> AsyncIterator[Command]:
        from ferryway_central.recovery import locations
        from ferryway_central.recovery.restic import default_binary

        keys = self.runtime.keys
        if keys is None:
            raise AccessError("the central is not set up", code="not_ready")
        async with self.runtime.session_factory() as db:
            targets = await locations.catalog_targets(db, keys)
        target = next((t for t in targets if t.key == str(destination_id)), None)
        if target is None or target.location is None:
            raise AccessError("the destination cannot be used", code="destination_invalid")
        location = target.location
        password = keys.catalog_password()
        env: dict[str, str] = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": "/tmp",  # noqa: S108 - restic needs a HOME; --no-cache keeps it unused
        }
        env.update(location.env)
        env["RESTIC_PASSWORD"] = password
        yield Command(
            default_binary(),
            ["-r", location.repository, "--no-cache", *location.options],
            env,
            [password, *location.hidden],
        )


def environment_secrets(env: Mapping[str, str]) -> list[str]:
    """Values of the environment that must never be shown (passwords, keys)."""
    return [v for k, v in env.items() if v and ("PASS" in k or "SECRET" in k or "KEY" in k)]
