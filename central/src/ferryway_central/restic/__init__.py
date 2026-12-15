"""restic as run by the central (stage 6): a subprocess wrapper with the same exit-code table
as the agent (restic 0.20.0, https://restic.readthedocs.io/en/stable/075_scripting.html).

The repository location and its environment (destination credentials, password) come from
the destinations module (stage 5); this package only runs commands. The password travels in
the child environment only, never on the command line, and error messages carry the last
restic error line with any line holding the password dropped.
"""

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

EXIT_CODES = {
    1: "failed",
    2: "failed",
    3: "incomplete",
    10: "repo_missing",
    11: "locked",
    12: "wrong_password",
    130: "interrupted",
}
DEFAULT_TIMEOUT = 600.0


class ResticError(Exception):
    """A restic command failed. ``code`` is a short machine code (``EXIT_CODES`` values,
    ``timeout``, ``not_found``); the message is safe to show and log."""

    def __init__(self, message: str, *, code: str, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


class Restic(Protocol):
    """What the central needs from restic on one repository."""

    async def snapshots(self, tags: Sequence[str]) -> list[dict[str, Any]]:
        """Snapshots carrying every tag of ``tags`` (``restic snapshots --json --tag a,b``)."""
        ...

    async def ls(self, snapshot_id: str) -> list[dict[str, Any]]:
        """Nodes of a snapshot (``restic ls --json <id>``), the snapshot line excluded."""
        ...

    async def backup(
        self, root: Path, *, host: str, tags: Sequence[str], parent: str | None
    ) -> dict[str, Any]:
        """``restic backup --json`` of ``root``; returns the summary (with ``snapshot_id``)."""
        ...

    async def unlock_remove_all(self) -> None:
        """``restic unlock --remove-all``."""
        ...

    async def dump(self, snapshot_id: str, path: str) -> bytes:
        """Content of one file of a snapshot (``restic dump <id> <path>``)."""
        ...


def _json_lines(data: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in data.splitlines():
        line = line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def safe_error(stderr: bytes, secrets: Sequence[str]) -> str:
    """Last meaningful stderr line (JSON ``message`` when restic printed JSON), at most 300
    characters, never a line containing one of ``secrets``."""
    for raw in reversed(stderr.decode("utf-8", "replace").splitlines()):
        line = raw.strip()
        if not line or any(s and s in line for s in secrets):
            continue
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                value = None
            if isinstance(value, dict) and isinstance(value.get("message"), str):
                line = value["message"]
                if any(s and s in line for s in secrets):
                    continue
        return line[:300]
    return ""


@dataclass
class ResticProcess:
    """Runs ``program`` against ``repository`` (for example ``rclone:DEST:root/repos/<id>``)
    with ``env`` added to a minimal environment (``PATH``, ``HOME``). ``env`` must hold
    ``RESTIC_PASSWORD``; it is never logged."""

    repository: str
    env: Mapping[str, str] = field(repr=False)
    program: str = "restic"
    extra_args: Sequence[str] = ()
    timeout: float = DEFAULT_TIMEOUT
    hidden: Sequence[str] = field(default=(), repr=False)
    """Further values never shown in an error (destination credentials)."""

    def _environment(self) -> dict[str, str]:
        base = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp"}  # noqa: S108
        base.update(self.env)
        return base

    async def run(self, *args: str, cwd: Path | None = None, ok: Sequence[int] = (0,)) -> bytes:
        """Run one command; an exit code outside ``ok`` raises :class:`ResticError`. Exit 3
        means "incomplete snapshot" for ``backup`` only: every other command accepts 0."""
        _code, stdout = await self._run(args, cwd, ok)
        return stdout

    async def _run(
        self, args: Sequence[str], cwd: Path | None, ok: Sequence[int]
    ) -> tuple[int, bytes]:
        argv = [self.program, "-r", self.repository, *self.extra_args, *args]
        secrets = [v for k, v in self.env.items() if "PASS" in k or "SECRET" in k]
        secrets += [v for v in self.hidden if v]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._environment(),
                cwd=cwd,
            )
        except FileNotFoundError:
            raise ResticError("restic is not installed on the central", code="not_found") from None
        try:
            async with asyncio.timeout(self.timeout):
                stdout, stderr = await proc.communicate()
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ResticError(
                f"restic {args[0]} did not finish within {self.timeout:.0f} s", code="timeout"
            ) from None
        except BaseException:
            # Cancelled (shutdown, a stopped operation): restic is stopped and reaped, never
            # left running on its own, nor its pipes left open.
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            raise
        code = proc.returncode or 0
        if code not in ok:
            message = safe_error(stderr, secrets) or f"restic {args[0]} failed"
            raise ResticError(message, code=EXIT_CODES.get(code, "failed"), exit_code=code)
        return code, stdout

    async def snapshots(self, tags: Sequence[str]) -> list[dict[str, Any]]:
        args = ["snapshots", "--json", "--no-lock"]
        if tags:
            args += ["--tag", ",".join(tags)]
        out = await self.run(*args)
        try:
            value = json.loads(out or b"[]")
        except ValueError:
            raise ResticError("restic snapshots printed no JSON", code="failed") from None
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    async def ls(self, snapshot_id: str) -> list[dict[str, Any]]:
        out = await self.run("ls", "--json", "--no-lock", snapshot_id)
        return [v for v in _json_lines(out) if v.get("struct_type") == "node"]

    async def backup(
        self, root: Path, *, host: str, tags: Sequence[str], parent: str | None
    ) -> dict[str, Any]:
        args = ["backup", "--json", "--host", host, "--tag", ",".join(tags)]
        if parent:
            args += ["--parent", parent]
        code, out = await self._run([*args, str(root)], None, (0, 3))
        summary = next(
            (
                dict(v)
                for v in reversed(_json_lines(out))
                if v.get("message_type") == "summary" and v.get("snapshot_id")
            ),
            None,
        )
        if code == 3:
            # Some files could not be read: the snapshot is incomplete. The central's own
            # trees must be whole, so it is removed (never adopted later) and the attempt
            # fails.
            if summary is not None:
                try:
                    await self.run("forget", str(summary["snapshot_id"]))
                except ResticError as err:
                    log.warning("incomplete snapshot not removed: %s", err)
            raise ResticError(
                "restic could not read every file of the tree", code="incomplete", exit_code=3
            )
        if summary is None:
            raise ResticError("restic backup printed no summary", code="failed")
        return summary

    async def dump(self, snapshot_id: str, path: str) -> bytes:
        return await self.run("dump", "--no-lock", snapshot_id, path)

    async def unlock_remove_all(self) -> None:
        await self.run("unlock", "--remove-all")
