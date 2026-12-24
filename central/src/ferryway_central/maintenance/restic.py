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
import logging
import os
import re
import signal
import ssl
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from ferryway_central import subprocesses

if TYPE_CHECKING:
    from ferryway_central.recovery.restic import RepositoryLocation
    from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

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
        proc = await subprocesses.start(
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

    task = asyncio.ensure_future(proc.communicate())
    try:
        out, err = await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGINT)
        try:
            await asyncio.wait_for(asyncio.shield(task), STOP_GRACE)
        except TimeoutError:
            await subprocesses.kill(proc, group=True)
            with contextlib.suppress(Exception):
                await task
        return Result(proc.returncode if proc.returncode is not None else -1, b"", "", True)
    except asyncio.CancelledError:
        # Its pipes are closed too, which ends communicate().
        await subprocesses.kill(proc, group=True)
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

    def portainer(
        self, instance_id: UUID, destination_id: UUID
    ) -> AbstractAsyncContextManager[Command]:
        """restic on the configuration backups of a Portainer instance (phase 2)."""
        ...

    def pair(
        self, source_repository_id: UUID, target_repository_id: UUID
    ) -> AbstractAsyncContextManager[Command]:
        """restic on ``target_repository_id`` with ``source_repository_id`` as the source of
        ``copy`` and ``init --copy-chunker-params`` (:func:`pair_command`)."""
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
    async def pair(
        self, source_repository_id: UUID, target_repository_id: UUID
    ) -> AsyncIterator[Command]:
        async with (
            self.repository(target_repository_id) as target,
            self.repository(source_repository_id) as source,
        ):
            yield pair_command(target, source)

    @asynccontextmanager
    async def catalog(self, destination_id: UUID) -> AsyncIterator[Command]:
        from ferryway_central.recovery import locations

        keys = self.runtime.keys
        if keys is None:
            raise AccessError("the central is not set up", code="not_ready")
        async with self.runtime.session_factory() as db:
            targets = await locations.catalog_targets(db, keys)
        target = next((t for t in targets if t.key == str(destination_id)), None)
        if target is None or target.location is None:
            raise AccessError("the destination cannot be used", code="destination_invalid")
        yield self._central_command(target.location, keys.catalog_password())

    @asynccontextmanager
    async def portainer(self, instance_id: UUID, destination_id: UUID) -> AsyncIterator[Command]:
        from ferryway_central.recovery import locations

        keys = self.runtime.keys
        if keys is None:
            raise AccessError("the central is not set up", code="not_ready")
        async with self.runtime.session_factory() as db:
            accesses = await locations.destinations(db, keys)
        access = next((a for a in accesses if a.destination_id == str(destination_id)), None)
        if access is None:
            raise AccessError("the destination cannot be used", code="destination_invalid")
        try:
            location = locations.portainer_location(access, str(instance_id))
        except locations.LocationError as err:
            raise AccessError(str(err), code="destination_invalid") from None
        yield self._central_command(location, keys.repository_password(instance_id))

    @staticmethod
    def _central_command(location: "RepositoryLocation", password: str) -> Command:
        """For the repositories only the central writes, without an agent's rclone process."""
        from ferryway_central.recovery.restic import default_binary

        env: dict[str, str] = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": "/tmp",  # noqa: S108 - restic needs a HOME; --no-cache keeps it unused
        }
        env.update(location.env)
        env["RESTIC_PASSWORD"] = password
        return Command(
            default_binary(),
            ["-r", location.repository, "--no-cache", *location.options],
            env,
            [password, *location.hidden],
        )


RCLONE_TARGET = "DEST"
RCLONE_SOURCE = "SRC"
_RCLONE_CONFIG = "RCLONE_CONFIG_"
_CA_CERT = "RCLONE_CA_CERT"


def _repository_of(cmd: Command) -> str:
    """The ``-r`` value of a command."""
    return cmd.prefix[cmd.prefix.index("-r") + 1]


SYSTEM_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian (the central image), Ubuntu, Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/cert.pem",
)


def system_ca_bundle(env: Mapping[str, str] | None = None) -> str | None:
    """The system's CA bundle file: ``SSL_CERT_FILE`` of the command or of the central, the
    one Python's OpenSSL uses, or a usual location. None when there is none."""
    candidates = [
        (env or {}).get("SSL_CERT_FILE"),
        os.environ.get("SSL_CERT_FILE"),
        ssl.get_default_verify_paths().cafile,
        *SYSTEM_CA_BUNDLES,
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def pair_command(target: Command, source: Command) -> Command:
    """One restic command on ``target`` that reads ``source`` too (``restic copy``, ``init
    --copy-chunker-params``). restic 0.20.0 takes the source from ``RESTIC_FROM_REPOSITORY`` and
    its password from ``RESTIC_FROM_PASSWORD`` (environment only, never the command line;
    https://restic.readthedocs.io/en/v0.20.0/075_scripting.html#environment-variables).

    Both stage 5 repositories are rclone remotes named ``DEST`` in their own environment; the
    source's ``RCLONE_CONFIG_DEST_*`` variables become ``RCLONE_CONFIG_SRC_*`` and its location
    ``rclone:SRC:...``, so the two ``rclone serve restic --stdio`` children restic starts (one
    per repository, both inheriting the same environment) each find their own remote. The
    global ``-o rclone.program`` applies to both.

    rclone has one CA setting for the process (``RCLONE_CA_CERT``, a list read as CSV from the
    environment), and a CA given there replaces the system's roots instead of adding to them
    (rclone ``fs/fshttp``: ``--ca-cert`` builds a new pool). So the setting lists every CA the
    two sides need: both files when both destinations have their own CA; when only one has,
    its file and the system's bundle (:func:`system_ca_bundle`), or the side with public
    certificates would trust nothing."""
    source_location = _repository_of(source)
    env = dict(target.env)
    rename = source_location.startswith(f"rclone:{RCLONE_TARGET}:")
    for key, value in source.env.items():
        if key.startswith(_RCLONE_CONFIG + RCLONE_TARGET + "_") and rename:
            env[_RCLONE_CONFIG + RCLONE_SOURCE + key[len(_RCLONE_CONFIG + RCLONE_TARGET) :]] = value
        elif key != _CA_CERT and key not in env:
            env[key] = value
    target_ca, source_ca = target.env.get(_CA_CERT), source.env.get(_CA_CERT)
    cas = [ca for ca in (target_ca, source_ca) if ca]
    if cas and not (target_ca and source_ca):
        bundle = system_ca_bundle(env)
        if bundle is None:
            log.warning(
                "no system CA bundle found: the destination without its own CA certificate "
                "cannot be reached by this command"
            )
        else:
            cas.append(bundle)
    if cas:
        env[_CA_CERT] = ",".join(dict.fromkeys(cas))
    if rename:
        source_location = f"rclone:{RCLONE_SOURCE}:" + source_location[len("rclone:DEST:") :]
    env["RESTIC_FROM_REPOSITORY"] = source_location
    env["RESTIC_FROM_PASSWORD"] = source.env.get("RESTIC_PASSWORD", "")
    hidden = [*target.hidden, *source.hidden]
    return Command(target.program, list(target.prefix), env, hidden)
