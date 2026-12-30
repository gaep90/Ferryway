"""The add-destination test (the specification: write, read and delete a test file).

Steps, each with a result, a duration and a safe message:

1. ``host_key`` (``sftp`` without a pinned key only): trust on first use. rclone writes the
   presented key into a configuration file only after a successful login
   (``--sftp-pin-host-key``, check D1), so the file is a throw-away one in a private temporary
   directory (mode 0600, removed at once). The key comes back for the administrator to confirm;
   the following steps already verify it.
2. ``connect``: ``lsf DEST:<root>``; a missing root is fine (it is created by the first write).
3. ``write_read_delete``: ``rcat`` a probe file, read it back and compare, ``deletefile``,
   ``lsf`` again to confirm it is gone. FTPS sends 5 files of 4 MiB, because vsftpd over
   TLS 1.3 loses large uploads at random while small ones pass (D1b); others 64 KiB. Probe
   names never start with a dot (vsftpd hides those and rclone's upload check fails; D1).
4. ``free_space``: ``about --json``; "not reported" is a pass (FTP and S3 do not report it).
5. ``existing_data``: ``repos/`` or ``catalog/`` already under the root: a warning (rebuild
   case, or another installation), never a failure.

Steps 1-4 must pass for a destination to be saved.
"""

import hashlib
import json
import logging
import os
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ferryway_central.db.models_destinations import DestinationKind
from ferryway_central.destinations import kinds, rclone
from ferryway_central.destinations.obscure import obscure

log = logging.getLogger(__name__)

PROBE_PREFIX = "ferryway-probe-"
SMALL_PROBE = 64 * 1024
FTPS_PROBE = 4 * 1024 * 1024
FTPS_PROBE_FILES = 5
REQUIRED = ("host_key", "connect", "write_read_delete", "free_space")


@dataclass
class Step:
    name: str
    ok: bool
    duration_ms: int
    message: str | None = None
    warning: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "duration_ms": self.duration_ms,
            "message": self.message,
            "warning": self.warning,
        }


@dataclass
class Space:
    total: int | None
    used: int | None
    free: int | None


@dataclass
class ProbeResult:
    steps: list[Step] = field(default_factory=list)
    space: Space | None = None
    host_key: str | None = None
    host_key_fingerprint: str | None = None
    existing_data: bool = False

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.steps if s.name in REQUIRED) and any(
            s.name == "free_space" for s in self.steps
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "steps": [s.as_dict() for s in self.steps],
            "space": None if self.space is None else self.space.__dict__,
            "host_key": self.host_key,
            "host_key_fingerprint": self.host_key_fingerprint,
            "existing_data": self.existing_data,
        }


class _Timer:
    def __init__(self) -> None:
        self.start = time.monotonic()

    def ms(self) -> int:
        return int((time.monotonic() - self.start) * 1000)


def _pin_config(s: kinds.Settings) -> str:
    p = s.params
    lines = [
        "[DEST]",
        "type = sftp",
        f"host = {p['host']}",
        f"port = {p['port']}",
        f"user = {p['user']}",
        "shell_type = none",
    ]
    if s.secrets.get("private_key"):
        lines.append("key_pem = " + s.secrets["private_key"].strip().replace("\n", "\\n"))
    else:
        lines.append(f"pass = {obscure(s.secrets['password'])}")
    return "\n".join(lines) + "\n"


async def pin_host_key(tools: rclone.Tools, s: kinds.Settings) -> tuple[str | None, str]:
    """The host key presented by an SFTP server (after a successful login), or None and a safe
    message."""
    directory = Path(tempfile.mkdtemp(prefix="ferryway-pin-"))
    try:
        conf = directory / "rclone.conf"
        fd = os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(_pin_config(s))
        args = ["--config", str(conf), *rclone.ONE_SHOT_FLAGS[2:], "lsf", "DEST:"]
        result = await rclone.run(tools.rclone, [*args, "--sftp-pin-host-key"], rclone.base_env())
        hidden = kinds.secret_values(s) + _secret_lines(conf)
        if result.code != 0:
            return None, rclone.safe_error(result, hidden)
        for line in conf.read_text("utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "host_keys" and value.strip():
                first = value.strip().split(",")[0]
                try:
                    return kinds.parse_host_key(first)[0], "host key received"
                except ValueError:
                    break
        return None, "the server presented no usable host key"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _secret_lines(conf: Path) -> list[str]:
    try:
        text = conf.read_text("utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() in ("pass", "key_pem") and value.strip():
            out.append(value.strip())
    return out


def _payloads(s: kinds.Settings) -> list[bytes]:
    if s.kind == DestinationKind.FTP and s.params.get("tls") != "none":
        return [secrets.token_bytes(FTPS_PROBE) for _ in range(FTPS_PROBE_FILES)]
    return [secrets.token_bytes(SMALL_PROBE)]


def _listing(result: rclone.Result) -> list[str]:
    return [line.strip() for line in result.out.decode("utf-8", "replace").splitlines()]


async def _write_read_delete(tools: rclone.Tools, r: rclone.Remote) -> str | None:
    """None when every probe file was written, read back identical and deleted; else why."""
    for data in _payloads(r.settings):
        name = PROBE_PREFIX + secrets.token_hex(8)
        target = f"{r.root}/{name}"
        res = await rclone.rclone(tools, r, "rcat", target, stdin=data)
        if res.code != 0:
            return "write failed: " + rclone.safe_error(res, r.hidden)
        res = await rclone.rclone(tools, r, "cat", target)
        if res.code != 0:
            await rclone.rclone(tools, r, "deletefile", target)
            return "read failed: " + rclone.safe_error(res, r.hidden)
        if hashlib.sha256(res.out).digest() != hashlib.sha256(data).digest():
            await rclone.rclone(tools, r, "deletefile", target)
            return "the file read back differs from the file written"
        res = await rclone.rclone(tools, r, "deletefile", target)
        if res.code != 0:
            return "delete failed: " + rclone.safe_error(res, r.hidden)
        res = await rclone.rclone(tools, r, "lsf", r.root)
        if res.code != 0:
            return "listing after delete failed: " + rclone.safe_error(res, r.hidden)
        if name in _listing(res):
            return "the test file is still there after delete"
    return None


def _space(out: bytes) -> Space | None:
    try:
        data = json.loads(out)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    def num(key: str) -> int | None:
        v = data.get(key)
        return int(v) if isinstance(v, int | float) and v >= 0 else None

    space = Space(num("total"), num("used"), num("free"))
    return space if any(v is not None for v in space.__dict__.values()) else None


async def free_space(tools: rclone.Tools, r: rclone.Remote) -> tuple[Space | None, str | None]:
    """Space of the destination, or None and why (``not reported`` when the backend has no
    ``about``)."""
    res = await rclone.rclone(tools, r, "about", r.root, "--json")
    if res.code == 0:
        space = _space(res.out)
        return space, None if space else "not reported"
    message = rclone.safe_error(res, r.hidden)
    if "support about" in message or "doesn't support" in message:
        return None, "not reported"
    if res.code == rclone.EXIT_DIR_NOT_FOUND:
        return None, "not reported"
    return None, message


INSIDE_CONTAINER = "inside the container"


def inside_container(path: Path, marker: Path = Path("/.dockerenv")) -> bool:
    """Whether ``path`` lies in the container's own filesystem, which goes away with the
    container (every update makes a new one): no volume or folder is mounted at or above it."""
    if not marker.exists():
        return False
    resolved = path.resolve()
    return not any(os.path.ismount(p) for p in (resolved, *resolved.parents) if p != p.parent)


async def probe(tools: rclone.Tools, s: kinds.Settings) -> ProbeResult:
    out = ProbeResult()
    if s.kind == DestinationKind.LOCAL and inside_container(Path(str(s.params["path"]))):
        out.steps.append(Step("connect", False, 0, INSIDE_CONTAINER))
        return out
    if s.kind == DestinationKind.SFTP and not s.params.get("host_keys"):
        t = _Timer()
        key, message = await pin_host_key(tools, s)
        out.steps.append(Step("host_key", key is not None, t.ms(), message))
        if key is None:
            return out
        out.host_key = key
        out.host_key_fingerprint = kinds.parse_host_key(key)[1]
        s = kinds.Settings(s.kind, s.root, {**s.params, "host_keys": key}, s.secrets)
    with rclone.remote(tools, s) as r:
        t = _Timer()
        res = await rclone.rclone(tools, r, "lsf", r.root)
        if res.code not in (0, rclone.EXIT_DIR_NOT_FOUND):
            out.steps.append(Step("connect", False, t.ms(), rclone.safe_error(res, r.hidden)))
            return out
        listing = _listing(res) if res.code == 0 else []
        note = None if res.code == 0 else "root folder not found: it will be created"
        out.steps.append(Step("connect", True, t.ms(), note))

        t = _Timer()
        failure = await _write_read_delete(tools, r)
        out.steps.append(Step("write_read_delete", failure is None, t.ms(), failure))
        if failure is not None:
            return out

        t = _Timer()
        space, why = await free_space(tools, r)
        reported_or_not = space is not None or why == "not reported"
        out.steps.append(Step("free_space", reported_or_not, t.ms(), why))
        out.space = space

        found = sorted(
            d.rstrip("/") for d in listing if d in (f"{kinds.REPOS_DIR}/", f"{kinds.CATALOG_DIR}/")
        )
        out.existing_data = bool(found)
        out.steps.append(
            Step(
                "existing_data",
                True,
                0,
                ("the folder already holds Ferryway data: " + ", ".join(found)) if found else None,
                warning=bool(found),
            )
        )
    return out
