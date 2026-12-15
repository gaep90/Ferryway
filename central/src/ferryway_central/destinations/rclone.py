"""Running rclone and restic as child processes.

Every child gets an explicit environment: ``PATH``, ``HOME=/tmp`` and the destination's
variables, nothing else from the central's own environment (which holds the database URL).
Arguments never carry a secret: credentials travel only in the environment, where only the
central's user can read them (``/proc/<pid>/environ`` is mode 0400; check D1). rclone runs with
``--config ""``: no configuration file is read or written and no notice is printed (D1).

Error text from a child reaches the API and the audit log only through :func:`safe_error`:
the last error line, timestamp removed, every secret value replaced by ``***``, clipped.
"""

import asyncio
import contextlib
import logging
import os
import re
import secrets
import signal
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ferryway_central.config import Settings as AppSettings
from ferryway_central.destinations import kinds

log = logging.getLogger(__name__)

BASE_ENV_PATH = "/usr/local/bin:/usr/bin:/bin"
STEP_TIMEOUT = 60.0
"""Seconds allowed to each one-shot rclone command."""
ONE_SHOT_FLAGS = (
    "--config",
    "",
    "--low-level-retries",
    "2",
    "--retries",
    "1",
    "--contimeout",
    "15s",
    "--timeout",
    "30s",
)
EXIT_DIR_NOT_FOUND = 3
"""rclone exit code "directory not found" (https://rclone.org/docs/#exit-code)."""
MAX_MESSAGE = 300
_TIMESTAMP = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(\.\d+)? ")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_ERROR_MARKERS = ("ERROR", "CRITICAL", "Fatal", "Failed", "error", "Fatal error")


@dataclass(frozen=True)
class Tools:
    """Program paths and directories, from the central's settings."""

    rclone: Path
    restic: Path
    socket_dir: Path
    cache_dir: Path

    @classmethod
    def of(cls, settings: AppSettings) -> "Tools":
        return cls(
            settings.rclone_program,
            settings.restic_program,
            settings.rclone_socket_dir,
            settings.restic_cache_dir,
        )

    def socket(self, destination_id: object) -> Path:
        return self.socket_dir / f"{destination_id}.sock"

    def ca_file(self, name: object) -> Path:
        return self.socket_dir / f"{name}.ca.pem"


def base_env() -> dict[str, str]:
    return {"PATH": BASE_ENV_PATH, "HOME": "/tmp"}  # noqa: S108 - tmpfs in the container


@dataclass
class Result:
    code: int
    out: bytes = field(repr=False)
    err: str = field(repr=False)
    timed_out: bool = False


def redact(text: str, hidden: Sequence[str]) -> str:
    for value in hidden:
        if value:
            text = text.replace(value, "***")
    return text


def safe_error(result: Result, hidden: Sequence[str], fallback: str = "failed") -> str:
    """A short, safe message for an rclone or restic failure."""
    if result.timed_out:
        return "no answer in time (timeout)"
    if result.code == 127 and not result.err:
        return "program not found"
    lines = [_TIMESTAMP.sub("", line).strip() for line in result.err.splitlines()]
    lines = [line for line in lines if line]
    chosen = next(
        (line for line in reversed(lines) if any(m in line for m in _ERROR_MARKERS)),
        lines[-1] if lines else fallback,
    )
    chosen = _CONTROL.sub(" ", redact(chosen, hidden))
    return chosen[:MAX_MESSAGE]


async def run(
    program: Path,
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    timeout: float = STEP_TIMEOUT,
    stdin: bytes | None = None,
) -> Result:
    """Run a child to completion (killed with its process group after ``timeout``)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            str(program),
            *args,
            env=dict(env),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError):
        return Result(127, b"", "")
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return Result(-1, b"", "", timed_out=True)
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        # Reaped too (a shutdown cancels a free-space read): no child left running and no
        # pipe left open.
        await proc.wait()
        raise
    assert proc.returncode is not None
    return Result(proc.returncode, out, err.decode("utf-8", "replace"))


@dataclass
class Remote:
    """A destination ready for rclone: environment, secret values to hide, the root."""

    settings: kinds.Settings
    env: dict[str, str] = field(repr=False)
    hidden: list[str] = field(repr=False)

    @property
    def root(self) -> str:
        return kinds.remote_root(self.settings)

    @property
    def repos(self) -> str:
        return kinds.remote_repos(self.settings)


def write_ca(path: Path, pem: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    tmp.write_text(pem, "ascii")
    tmp.chmod(0o644)  # a public certificate
    os.replace(tmp, path)


@contextlib.contextmanager
def remote(tools: Tools, s: kinds.Settings, ca_name: object | None = None) -> Iterator[Remote]:
    """The environment of ``s``. A destination CA is written to the socket directory (as
    ``<ca_name>.ca.pem``; a random name removed afterwards when ``ca_name`` is None)."""
    ca_path: Path | None = None
    temporary = ca_name is None
    if kinds.needs_ca_file(s):
        ca_path = tools.ca_file(ca_name if ca_name is not None else f"probe-{secrets.token_hex(8)}")
        write_ca(ca_path, s.params["ca_pem"])
    try:
        env = base_env() | kinds.rclone_env(s, str(ca_path) if ca_path else None)
        yield Remote(s, env, kinds.secret_values(s, env))
    finally:
        if ca_path is not None and temporary:
            ca_path.unlink(missing_ok=True)


async def rclone(
    tools: Tools,
    r: Remote,
    *args: str,
    stdin: bytes | None = None,
    timeout: float = STEP_TIMEOUT,
) -> Result:
    return await run(tools.rclone, [*ONE_SHOT_FLAGS, *args], r.env, stdin=stdin, timeout=timeout)


async def version(program: Path) -> str | None:
    """First line of ``<program> version`` (rclone and restic both answer it)."""
    result = await run(program, ["version"], base_env(), timeout=10)
    if result.code != 0:
        return None
    first = result.out.decode("utf-8", "replace").strip().splitlines()
    return first[0][:128] if first else None
