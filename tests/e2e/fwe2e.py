"""Helpers of the end-to-end tests: the composed stack, the API client, TOTP, agent containers.

Standard library only: the runner image is a stock Python (or Playwright) image plus the
Docker CLI. Every Docker resource created here is named ``<project>-...`` where the project
name starts with ``fw-e2e-``, carries the label ``fw-e2e=<project>`` where Docker allows it,
and is removed by :meth:`Stack.down` (``./dev`` removes leftovers by name and label too).

Values are invented: node names ``node-example-*``, the agent host ``agent.example.test``
(a network alias of the proxy inside the test network), throw-away passwords generated per run.
"""

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import secrets
import shlex
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = [ROOT / "deploy/central/compose.yaml", ROOT / "tests/e2e/compose.e2e.yaml"]
AGENT_HOST = "agent.example.test"
AGENT_PORT = 8443
ADMIN_USER = "admin-example"
DEFAULT_AGENT_IMAGE = "ferryway-agent:dev"  # default of the central's nodes.agent_image setting

_T0 = time.monotonic()


def log(message: str) -> None:
    print(f"[e2e {time.monotonic() - _T0:7.1f}s] {message}", flush=True)


class E2EError(AssertionError):
    pass


def wait_for[T](what: str, probe: Callable[[], T | None], timeout: float, every: float = 0.5) -> T:
    """Call ``probe`` until it returns something other than None/False; fail after ``timeout``."""
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value is not None and value is not False:
            return value
        if time.monotonic() > deadline:
            raise E2EError(f"timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(every)


def sh(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a command (no shell). Output is captured unless ``capture`` is False."""
    result = subprocess.run(list(args), text=True, capture_output=capture, check=False)  # noqa: S603
    if check and result.returncode != 0:
        raise E2EError(
            f"command failed ({result.returncode}): {args[0]} {args[1] if len(args) > 1 else ''}"
            f"\n{result.stderr if capture else ''}"
        )
    return result


# --- TOTP (RFC 6238: SHA-1, 6 digits, 30 s) ---------------------------------------------


def totp_code(secret: str, step: int) -> str:
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


@dataclass
class Totp:
    """Codes for one credential. The central accepts one step before and after the current
    one and never a step at or below the last one used (replay protection), so each call
    returns a code for a fresh step and waits only when the three accepted steps are spent."""

    secret: str
    last_step: int = -1

    def next_code(self) -> str:
        while True:
            now = time.time()
            current = int(now) // 30
            into = now - current * 30
            # A code for the previous step is safe only early in the current step.
            low = current - 1 if into < 20 else current
            step = max(self.last_step + 1, low)
            if step <= current + 1:
                self.last_step = step
                return totp_code(self.secret, step)
            time.sleep((step - 1) * 30 - now + 1)


# --- HTTP API -------------------------------------------------------------------------------


class ApiError(E2EError):
    def __init__(self, method: str, path: str, status: int, body: str) -> None:
        super().__init__(f"{method} {path} -> {status}: {body[:300]}")
        self.status = status
        self.body = body


class Api:
    """JSON client of ``/api/v1`` with a cookie jar and the CSRF header."""

    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        expect: int | tuple[int, ...] = (200, 201, 204),
    ) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        url = self.base + "/api/v1" + path  # always the http:// URL of the app
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if method not in ("GET", "HEAD"):
            req.add_header("X-Requested-With", "ferryway")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with self.opener.open(req, timeout=30) as resp:
                status, text = resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            status, text = err.code, err.read().decode()
        wanted = (expect,) if isinstance(expect, int) else expect
        if status not in wanted:
            raise ApiError(method, path, status, text)
        return json.loads(text) if text else None


# --- the composed stack ---------------------------------------------------------------------


@dataclass
class Stack:
    project: str
    runner: str | None = None  # this container's name, joined to the project network
    agents: list[str] = field(default_factory=list)

    @property
    def network(self) -> str:
        return f"{self.project}_internal"

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        files = [a for f in COMPOSE_FILES for a in ("-f", str(f))]
        return sh("docker", "compose", "-p", self.project, *files, *args, check=check)

    def up(self) -> None:
        log(f"starting central + caddy (project {self.project})")
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "120")
        if self.runner:
            sh("docker", "network", "connect", self.network, self.runner)

    def container(self, service: str) -> str:
        return f"{self.project}-{service}-1"

    def logs(self, container: str) -> str:
        result = sh("docker", "logs", container, check=False)
        return result.stdout + result.stderr

    def setup_code(self) -> str:
        def probe() -> str | None:
            found = re.findall(r"Setup code: (\S+)", self.logs(self.container("app")))
            return found[-1] if found else None

        return wait_for("the setup code in the central log", probe, 60)

    def down(self) -> None:
        log("tearing down")
        if self.runner:
            sh("docker", "network", "disconnect", "-f", self.network, self.runner, check=False)
        labelled = self.labelled()
        if labelled:
            sh("docker", "rm", "-f", "-v", *labelled, check=False)
        volumes = sh(
            "docker", "volume", "ls", "-q", "--filter", f"label=fw-e2e={self.project}", check=False
        ).stdout.split()
        if volumes:
            sh("docker", "volume", "rm", "-f", *volumes, check=False)
        self.compose("down", "-v", "--remove-orphans", "--timeout", "5", check=False)

    def labelled(self) -> list[str]:
        """Agent containers of this project, also those started by the browser test."""
        return sh(
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=fw-e2e={self.project}",
            "--format",
            "{{.Names}}",
            check=False,
        ).stdout.split()

    def dump_logs(self) -> None:
        for name in [self.container("app"), self.container("caddy"), *self.labelled()]:
            print(f"----- logs of {name} -----", file=sys.stderr)
            print(self.logs(name)[-8000:], file=sys.stderr)

    # --- agents ---------------------------------------------------------------------------

    def adapt_command(self, command: str, label: str) -> tuple[list[str], str]:
        """The ``docker run`` line shown by the central, adapted to the test: container and
        state volume names prefixed with the project, the test network and a label added, and
        the default agent image replaced by this run's ``fw-e2e-<id>-agent`` build
        (``FW_AGENT_IMAGE``). Everything else (environment, socket mount, options) is kept
        verbatim."""
        args = shlex.split(command)
        if args[:3] != ["docker", "run", "-d"]:
            raise E2EError(f"unexpected enrolment command start: {args[:3]}")
        name = f"{self.project}-{label}"
        out: list[str] = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--name":
                out += ["--name", name]
                i += 2
                continue
            if a == "-v" and args[i + 1].endswith(":/state"):
                out += ["-v", f"{name}-state:/state"]
                i += 2
                continue
            out.append(a)
            i += 1
        image_at = len(out) - 1
        test_image = os.environ.get("FW_AGENT_IMAGE")
        if test_image:
            if out[image_at] != DEFAULT_AGENT_IMAGE:
                raise E2EError(f"unexpected agent image in the command: {out[image_at]}")
            out[image_at] = test_image
        extra = ["--network", self.network, "--label", f"fw-e2e={self.project}"]
        out[image_at:image_at] = extra
        return out, name

    def remove_agent(self, name: str) -> None:
        sh("docker", "rm", "-f", "-v", name, check=False)
        sh("docker", "volume", "rm", "-f", f"{name}-state", check=False)
        self.agents.remove(name)

    def run_agent(self, command: str, label: str) -> str:
        args, name = self.adapt_command(command, label)
        self.agents.append(name)
        sh("docker", "volume", "create", "--label", f"fw-e2e={self.project}", f"{name}-state")
        sh(*args)
        log(f"agent container {name} started")
        return name


def new_password() -> str:
    return "e2e-" + secrets.token_urlsafe(18)


def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set (run through ./dev e2e)")
    return value


def _cli() -> int:
    """``python3 fwe2e.py run-agent <label>``: run the enrolment command read from stdin as an
    agent container of the current project (used by the browser test); prints its name."""
    if len(sys.argv) != 3 or sys.argv[1] != "run-agent":
        print("usage: fwe2e.py run-agent <label>  (command on stdin)", file=sys.stderr)
        return 2
    stack = Stack(project=env("FW_PROJECT"))
    print(stack.run_agent(sys.stdin.read().strip(), sys.argv[2]))
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
