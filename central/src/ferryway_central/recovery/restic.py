"""Running restic against an abstract repository location.

A :class:`RepositoryLocation` is what restic needs to reach a repository: the ``-r`` value,
extra options (``-o rclone.program=...``) and extra environment variables (destination
credentials). Stage 5 builds locations for its destination kinds; this module only runs restic.

Secrets never travel as arguments: the password goes in ``RESTIC_PASSWORD`` and credentials in
the location's environment, both only in the child's environment, which is built from scratch
(nothing of the central's own environment is inherited except ``PATH``). restic's standard error
is reduced to a safe one-line message (:func:`safe_message`) before it reaches a log or an API
answer.

Exit codes (restic 0.20.0, documented since 0.17; stage 5 check D3 and the stage 11 check):
0 ok, 1 fatal, 3 incomplete backup, 10 repository does not exist, 11 locked, 12 wrong password.
"""

import asyncio
import contextlib
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from ferryway_central import subprocesses

EXIT_OK = 0
EXIT_NO_REPOSITORY = 10
EXIT_LOCKED = 11
EXIT_WRONG_PASSWORD = 12

DEFAULT_TIMEOUT = 300.0
_MESSAGE_MAX = 300


class ResticError(Exception):
    """restic failed. ``message`` is safe to show (no secret, no environment value)."""

    def __init__(self, message: str, *, exit_code: int | None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class RepositoryNotFoundError(ResticError):
    """No repository at the location (exit 10)."""


class WrongPasswordError(ResticError):
    """The password does not open the repository (exit 12)."""


class RepositoryLockedError(ResticError):
    """The repository is locked (exit 11)."""


class ResticUnavailableError(ResticError):
    """The restic program cannot be started."""


@dataclass(frozen=True, repr=False)
class RepositoryLocation:
    """Where a repository is. ``env`` may hold credentials: it is never logged or shown;
    ``label`` is the safe description used in logs and answers."""

    repository: str
    label: str
    options: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    hidden: tuple[str, ...] = ()
    """Further values never shown in a message (a destination password in clear, when the
    environment holds it obscured)."""

    def __repr__(self) -> str:
        return f"RepositoryLocation({self.label!r})"


@dataclass(frozen=True)
class Snapshot:
    id: str
    time: datetime
    hostname: str
    tags: tuple[str, ...]
    paths: tuple[str, ...]

    @classmethod
    def from_json(cls, item: Mapping[str, Any]) -> "Snapshot":
        return cls(
            id=str(item["id"]),
            time=datetime.fromisoformat(str(item["time"])),
            hostname=str(item.get("hostname", "")),
            tags=tuple(str(t) for t in item.get("tags") or ()),
            paths=tuple(str(p) for p in item.get("paths") or ()),
        )

    def tag_value(self, prefix: str) -> str | None:
        """Value of the first ``<prefix>=<value>`` tag."""
        for tag in self.tags:
            if tag.startswith(prefix + "="):
                return tag[len(prefix) + 1 :]
        return None


_EXIT_ERROR_RE = re.compile(r'"message_type"\s*:\s*"exit_error"')


def safe_message(stderr: bytes, secrets: Sequence[str] = ()) -> str:
    """A short message from restic's standard error: the ``exit_error`` message when restic
    printed one (``--json``), else the last non-empty line. Known secret values are masked, as a
    last guard (restic does not print them), and the text is cut to a few hundred characters."""
    text = stderr.decode("utf-8", "replace")
    message = ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        if _EXIT_ERROR_RE.search(line):
            with contextlib.suppress(ValueError, TypeError):
                message = str(json.loads(line).get("message", ""))
                break
        if not message:
            message = line
    message = " ".join(message.split())
    # Longest first: a shorter value inside a longer secret must not break its match.
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        message = message.replace(secret, "***")
    return message[:_MESSAGE_MAX]


def default_binary() -> str:
    """restic on ``PATH`` (the central image installs it as ``/usr/bin/restic``)."""
    return shutil.which("restic") or "restic"


class Restic:
    """Runs restic commands for one repository location with one password."""

    def __init__(
        self,
        location: RepositoryLocation,
        password: str,
        *,
        binary: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.location = location
        self._password = password
        self._binary = binary or default_binary()
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"Restic({self.location.label!r})"

    def _env(self) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": "/tmp",  # noqa: S108 - restic needs a HOME; --no-cache keeps it unused
            "RESTIC_PROGRESS_FPS": "0.016",
        }
        env.update(self.location.env)
        env["RESTIC_PASSWORD"] = self._password
        return env

    async def run(
        self, *args: str, stdin: bytes | BinaryIO | None = None, stdout: BinaryIO | None = None
    ) -> bytes:
        """Run ``restic -r <repo> --no-cache <options> <args>``; returns standard output (empty
        when it goes to the file ``stdout``). An open file as ``stdin`` is read by restic itself.

        Raises a :class:`ResticError` subclass on a non-zero exit."""
        argv = [
            self._binary,
            "-r",
            self.location.repository,
            "--no-cache",
            *self.location.options,
            *args,
        ]
        source: int | BinaryIO = asyncio.subprocess.DEVNULL
        if stdin is not None:
            source = asyncio.subprocess.PIPE if isinstance(stdin, bytes) else stdin
        try:
            proc = await subprocesses.start(
                *argv,
                stdin=source,
                stdout=asyncio.subprocess.PIPE if stdout is None else stdout,
                stderr=asyncio.subprocess.PIPE,
                env=self._env(),
            )
        except OSError:
            raise ResticUnavailableError(
                "the restic program cannot be started", exit_code=None
            ) from None
        try:
            data = stdin if isinstance(stdin, bytes) else None
            out, err = await asyncio.wait_for(proc.communicate(data), self._timeout)
        except TimeoutError:
            await subprocesses.kill(proc)
            raise ResticError(
                f"restic did not finish within {int(self._timeout)} s", exit_code=None
            ) from None
        except BaseException:
            await subprocesses.kill(proc)
            raise
        code = proc.returncode
        if code == EXIT_OK:
            return out or b""
        # Only real secrets: the location's environment also holds short plain values
        # (port, kind, user) that would cut a longer secret before it is masked.
        message = safe_message(err, [self._password, *self.location.hidden])
        error_type: type[ResticError] = {
            EXIT_NO_REPOSITORY: RepositoryNotFoundError,
            EXIT_WRONG_PASSWORD: WrongPasswordError,
            EXIT_LOCKED: RepositoryLockedError,
        }.get(code if code is not None else -1, ResticError)
        raise error_type(message or f"restic exited with code {code}", exit_code=code)

    # --- commands ------------------------------------------------------------------------

    async def init(self) -> None:
        await self.run("init", "--json")

    async def snapshots(self, *tags: str) -> list[Snapshot]:
        args = ["snapshots", "--json"]
        for tag in tags:
            args += ["--tag", tag]
        out = await self.run(*args)
        try:
            items = json.loads(out or b"[]")
        except ValueError:
            raise ResticError("restic answered snapshots with invalid JSON", exit_code=0) from None
        return [Snapshot.from_json(item) for item in items or []]

    async def backup_stdin(
        self, data: bytes, *, filename: str, host: str, tags: Sequence[str]
    ) -> str:
        """Store ``data`` as ``/<filename>``; returns the new snapshot id."""
        return await self._backup(data, filename, host, tags)

    async def backup_file(
        self, path: Path, *, filename: str, host: str, tags: Sequence[str]
    ) -> str:
        """Store the content of the complete file ``path`` as ``/<filename>``, never held in
        memory; returns the new snapshot id. Read through ``--stdin``, so that nothing of the
        central's own folders is in the snapshot."""
        with path.open("rb") as source:
            return await self._backup(source, filename, host, tags)

    async def _backup(
        self, source: bytes | BinaryIO, filename: str, host: str, tags: Sequence[str]
    ) -> str:
        args = ["backup", "--stdin", "--stdin-filename", filename, "--host", host, "--json"]
        for tag in tags:
            args += ["--tag", tag]
        out = await self.run(*args, stdin=source)
        for line in reversed(out.decode("utf-8", "replace").splitlines()):
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                item = json.loads(line)
                if item.get("message_type") == "summary" and item.get("snapshot_id"):
                    return str(item["snapshot_id"])
        raise ResticError("restic did not report the new snapshot", exit_code=0)

    async def dump(self, snapshot_id: str, path: str) -> bytes:
        return await self.run("dump", snapshot_id, path)

    async def dump_to(self, snapshot_id: str, path: str, to: BinaryIO) -> None:
        """Write a file of a snapshot into the open file ``to``. Without restic's lock: a check
        or a clean-up in progress never makes the reader wait."""
        await self.run("dump", "--no-lock", snapshot_id, path, stdout=to)

    async def unlock_all(self) -> None:
        """Remove every lock restic finds: only when nothing else can be on the repository."""
        await self.run("unlock", "--remove-all")

    async def forget(self, snapshot_ids: Sequence[str]) -> None:
        if snapshot_ids:
            await self.run("forget", *snapshot_ids)

    async def prune(self) -> None:
        await self.run("prune", "--quiet")

    async def config(self) -> dict[str, Any]:
        out = await self.run("cat", "config", "--json")
        try:
            value = json.loads(out)
        except ValueError:
            raise ResticError("restic answered cat config with invalid JSON", exit_code=0) from None
        if not isinstance(value, dict):
            raise ResticError("restic answered cat config with invalid JSON", exit_code=0)
        return value
