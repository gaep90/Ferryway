"""Helpers of the end-to-end tests: the composed stack, the API client, TOTP, agent containers.

Standard library only: the runner image is a stock Python (or Playwright) image plus the
Docker CLI. Every Docker resource created here is named ``<project>-...`` where the project
name starts with ``fw-e2e-``, carries the label ``fw-e2e=<project>`` where Docker allows it,
and is removed by :meth:`Stack.down` (``./dev`` removes leftovers by name and label too).

Agents never run on the test host's engine (other projects run there, and an agent inventories
every container of its engine): they run inside Docker-in-Docker engines (:class:`Engine`) on
the test network, so the inventory, the definition reads and their service containers see
only what the tests deploy.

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
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = [ROOT / "deploy/central/compose.yaml", ROOT / "tests/e2e/compose.e2e.yaml"]
if os.environ.get("FW_FROM_CENTRAL"):  # the upgrade test starts from a published version
    COMPOSE_FILES.append(ROOT / "tests/e2e/compose.e2e-old.yaml")
AGENT_HOST = "agent.example.test"
AGENT_PORT = 8443
ADMIN_USER = "admin-example"
DEFAULT_AGENT_IMAGE = "ferryway-agent:dev"  # default of the central's nodes.agent_image setting
# Node engines: Docker Engine 28.0, the oldest supported version (stage 4 design, K8).
NODE_IMAGE = "docker:28.0.4-dind"
BUSYBOX_IMAGE = "busybox:1.37.0"
AGENT_NETWORK = "fw-e2e-agents"  # user-defined network inside a node engine (embedded DNS)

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


def sh(
    *args: str, check: bool = True, capture: bool = True, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command (no shell). Output is captured unless ``capture`` is False."""
    result = subprocess.run(  # noqa: S603
        list(args), text=True, capture_output=capture, check=False, input=stdin
    )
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
    returns a code for a fresh step, good for 30 seconds at least, and waits only when the current
    step and the next one are spent."""

    secret: str
    last_step: int = -1

    def next_code(self) -> str:
        while True:
            now = time.time()
            current = int(now) // 30
            # Never a code of the previous step: it can have 10 seconds left, and a busy machine
            # took longer to answer a request (seen on 24 Dec, "code_rejected" in the setup).
            step = max(self.last_step + 1, current)
            if step <= current + 1:
                self.last_step = step
                return totp_code(self.secret, step)
            time.sleep((step - 1) * 30 - now + 1)


# --- keys (HKDF-SHA256, RFC 5869, as in central/src/ferryway_central/security/keys.py) ---------


def hkdf_sha256(key: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(b"\0" * 32, key, hashlib.sha256).digest()  # no salt: HashLen zeros
    out, block = b"", b""
    for counter in range(1, -(-length // 32) + 1):
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
    return out[:length]


def repo_password(master_key: str, repository_id: str) -> str:
    """restic password of a stack repository: HKDF of the master key with the label
    ``ferryway/v1/repo-password/<id>``, base64url without padding (what the offline
    ``ferryway-recover repo-password`` prints). Checked against the shared test vectors."""
    _check_vectors()
    return _repo_password(master_key, repository_id)


def _repo_password(master_key: str, repository_id: str) -> str:
    compact = master_key.replace("-", "").upper()
    key = base64.b32decode(compact + "=" * (-len(compact) % 8))
    label = f"ferryway/v1/repo-password/{repository_id}".encode()
    return base64.urlsafe_b64encode(hkdf_sha256(key, label)).decode().rstrip("=")


def _check_vectors() -> None:
    vectors = json.loads((ROOT / "testdata/key-derivation-vectors.json").read_text())["vectors"]
    for v in vectors:
        if "repository_id" not in v or "expected_password" not in v:
            continue
        if _repo_password(v["master_key"], v["repository_id"]) != v["expected_password"]:
            raise E2EError("repository password derivation does not match the test vectors")


# --- HTTP API -------------------------------------------------------------------------------


class ApiError(E2EError):
    def __init__(self, method: str, path: str, status: int, body: str) -> None:
        super().__init__(f"{method} {path} -> {status}: {body[:300]}")
        self.status = status
        self.body = body


class CentralDownError(E2EError):
    """No HTTP answer at all (the central is stopped or starting)."""


class Api:
    """JSON client of ``/api/v1`` with a cookie jar and the CSRF header. Every answer body is
    kept in ``answers`` (for the leak checks) unless the call passes ``clear=True`` (the only
    answers allowed to hold secrets: the clear view of a definition)."""

    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        self.answers: list[tuple[str, str]] = []
        self.last_status = 0  # status of the last answer (the crawl of P17 records it)

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        expect: int | tuple[int, ...] = (200, 201, 204),
        clear: bool = False,
        raw: bool = False,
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
        except (urllib.error.URLError, OSError) as err:
            raise CentralDownError(f"{method} {path}: no answer from the central ({err})") from None
        if not clear:
            self.answers.append((f"{method} {path}", text))
        self.last_status = status
        wanted = (expect,) if isinstance(expect, int) else expect
        if status not in wanted:
            raise ApiError(method, path, status, text)
        if raw:  # a download (CSV, JSON file): the text as it came
            return text
        return json.loads(text) if text else None


# --- node engines ---------------------------------------------------------------------------


def ensure_images(*refs: str) -> None:
    """Pull the pinned public images that are not on the test host yet."""
    for ref in refs:
        if sh("docker", "image", "inspect", ref, check=False).returncode != 0:
            log(f"pulling {ref}")
            sh("docker", "pull", "-q", ref)


def container_ip(container: str, network: str) -> str:
    out = sh("docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container).stdout
    ip = (json.loads(out).get(network) or {}).get("IPAddress")
    if not ip:
        raise E2EError(f"{container} has no address on {network}")
    return str(ip)


@dataclass
class Engine:
    """A Docker Engine for agents: privileged Docker-in-Docker (``NODE_IMAGE``) on the test
    network, its API on ``tcp://<name>:2375`` inside that network only. Everything created in
    it goes away with the container (its ``/var/lib/docker`` is an anonymous volume).

    Containers on the engine's default bridge get the DNS servers of the engine's daemon
    (``--dns``): the test runner's :class:`DnsRelay`, so they resolve the test names too (the
    agent container that Portainer creates is on the default bridge). Containers on a
    user-defined network inside the engine (``AGENT_NETWORK``) use Docker's embedded DNS,
    which forwards to the same ``--dns`` servers. Docker's embedded DNS does not forward
    single-label names, so containers inside the engine reach the test network by dotted names
    (``<label>.example.test``, network aliases)."""

    project: str
    label: str  # name suffix: the container is <project>-<label>

    @property
    def name(self) -> str:
        return f"{self.project}-{self.label}"

    @property
    def alias(self) -> str:
        """Name of the engine on the test network that also resolves inside engines."""
        return f"{self.label}.example.test"

    @property
    def host(self) -> str:
        return f"tcp://{self.name}:2375"

    def docker(
        self, *args: str, check: bool = True, stdin: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The Docker CLI against this engine."""
        return sh("docker", "-H", self.host, *args, check=check, stdin=stdin)

    def exec(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        """A command in the engine container itself (its file system is the node's host)."""
        return sh("docker", "exec", "-i", self.name, *args, stdin=stdin)

    def start(self, network: str, dns: str, extra_args: tuple[str, ...] = ()) -> None:
        log(f"starting node engine {self.name}")
        sh(
            "docker", "run", "-d", "--privileged", "--name", self.name,
            "--label", f"fw-e2e={self.project}", "--network", network,
            "--network-alias", self.alias,
            # /run on a tmpfs, as on a real host: after a kill (the power loss of the backup
            # test, P6) containerd's pid file would survive and could name a live process,
            # and the engine would not start again (observed with Engine 28.0.4).
            "-e", "DOCKER_TLS_CERTDIR=", "--tmpfs", "/run", *extra_args, NODE_IMAGE,
            "--host=tcp://0.0.0.0:2375", "--host=unix:///var/run/docker.sock", "--tls=false",
            f"--dns={dns}",
        )  # fmt: skip
        wait_for(
            f"{self.name} to answer",
            lambda: self.docker("version", check=False).returncode == 0,
            90,
            every=1,
        )
        self.docker("network", "create", AGENT_NETWORK)

    def engine_id(self) -> str:
        return self.docker("info", "--format", "{{.ID}}").stdout.strip()

    def load(self, *images: str) -> None:
        """Copy images from the test host's engine (``docker save | docker load``)."""
        save = subprocess.Popen(  # noqa: S603
            ["docker", "save", *images],  # noqa: S607
            stdout=subprocess.PIPE,
        )
        assert save.stdout is not None
        load = subprocess.run(  # noqa: S603
            ["docker", "-H", self.host, "load", "-q"],  # noqa: S607
            stdin=save.stdout,
            capture_output=True,
            check=False,
        )
        save.stdout.close()
        if save.wait() != 0 or load.returncode != 0:
            raise E2EError(f"could not copy {images} into {self.name}: {load.stderr[-300:]!r}")

    def write_file(self, path: str, content: str) -> None:
        """Write a file on the node's host (the engine container)."""
        self.exec("sh", "-c", 'mkdir -p "$(dirname "$1")" && cat > "$1"', "sh", path, stdin=content)

    def remove(self) -> None:
        sh("docker", "rm", "-f", "-v", self.name, check=False)


class DnsRelay:
    """UDP DNS relay on the runner's address in the test network: each query is passed to
    Docker's embedded DNS server (127.0.0.11) of the runner, which knows the test names. Node
    engines use it as their ``--dns`` server (see :class:`Engine`). Unprivileged: Docker
    lets containers bind ports below 1024 (``net.ipv4.ip_unprivileged_port_start=0``)."""

    UPSTREAM = ("127.0.0.11", 53)

    def __init__(self, address: str) -> None:
        self.address = address
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((address, 53))
        threading.Thread(target=self._serve, name="dns-relay", daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                query, client = self.sock.recvfrom(4096)
            except OSError:
                return
            threading.Thread(target=self._answer, args=(query, client), daemon=True).start()

    def _answer(self, query: bytes, client: tuple[str, int]) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as up:
            up.settimeout(5)
            try:
                up.sendto(query, self.UPSTREAM)
                self.sock.sendto(up.recv(4096), client)
            except OSError:
                pass  # the client retries


# --- the composed stack ---------------------------------------------------------------------


@dataclass
class Stack:
    project: str
    runner: str | None = None  # this container's name, joined to the project network
    agents: list[str] = field(default_factory=list)  # agent containers in ``node``
    engines: list[Engine] = field(default_factory=list)
    relay: DnsRelay | None = None

    @property
    def network(self) -> str:
        return f"{self.project}_internal"

    @property
    def node(self) -> Engine:
        """The engine where the shown enrolment commands run (``node-example-*`` agents)."""
        return Engine(self.project, "node")

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        files = [a for f in COMPOSE_FILES for a in ("-f", str(f))]
        return sh("docker", "compose", "-p", self.project, *files, *args, check=check)

    def up(self) -> None:
        ensure_images(NODE_IMAGE, BUSYBOX_IMAGE)  # busybox: the owner of the backup folder
        log(f"starting central + caddy (project {self.project})")
        self.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "120")
        if not self.runner:
            raise E2EError("FW_RUNNER is not set (run through ./dev e2e)")
        sh("docker", "network", "connect", self.network, self.runner)
        self.relay = DnsRelay(container_ip(self.runner, self.network))
        self.start_engine(self.node)
        self.node.load(env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)

    def start_engine(self, engine: Engine) -> Engine:
        assert self.relay is not None
        self.engines.append(engine)
        engine.start(self.network, self.relay.address)
        return engine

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
        """Containers of this run on the test host (node engines and helpers)."""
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

    def report_central(self) -> None:
        """What the central logged about itself, also when every check passed: a transaction
        that gave up, a migration's checks started again, an error with its first own line."""
        shown = sh("docker", "logs", "-t", self.container("app"), check=False)
        words = ("write transaction", "running them again", "trying again", " failed", "Error:")
        lines = [
            line[:300]
            for line in (shown.stdout + shown.stderr).splitlines()
            if any(w in line for w in words) and not line.partition(" ")[2].startswith(" ")
        ]
        log(f"the central's own log: {len(lines)} lines to look at")
        for line in lines[-40:]:
            print("  " + line, file=sys.stderr)

    def dump_logs(self) -> None:
        for name in [self.container("app"), self.container("caddy")]:
            print(f"----- logs of {name} -----", file=sys.stderr)
            print(self.logs(name)[-8000:], file=sys.stderr)
        for engine in self.engines:
            print(f"----- log of the node engine {engine.name} -----", file=sys.stderr)
            print(self.logs(engine.name)[-3000:], file=sys.stderr)
            names = engine.docker("ps", "-a", "--format", "{{.Names}}", check=False).stdout
            for name in names.split():
                result = engine.docker("logs", name, check=False)
                print(f"----- logs of {name} in {engine.label} -----", file=sys.stderr)
                print((result.stdout + result.stderr)[-6000:], file=sys.stderr)

    # --- agents (in the node engine) --------------------------------------------------------

    def adapt_command(
        self, command: str, label: str, engine: Engine | None = None
    ) -> tuple[list[str], str]:
        """The ``docker run`` line shown by the central, adapted to the test: run against the
        node engine (``docker -H``), container and state volume names prefixed with the
        project, the engine's user-defined network and a label added, and the default agent
        image replaced by this run's ``fw-e2e-<id>-agent`` build (``FW_AGENT_IMAGE``, copied
        into the engine). Everything else (environment, socket mount, options) is kept
        verbatim; the socket is the node engine's."""
        args = shlex.split(command)
        if args[:3] != ["docker", "run", "-d"]:
            raise E2EError(f"unexpected enrolment command start: {args[:3]}")
        name = f"{self.project}-{label}"
        out: list[str] = ["docker", "-H", (engine or self.node).host]
        i = 1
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
        extra = ["--network", AGENT_NETWORK, "--label", f"fw-e2e={self.project}"]
        out[image_at:image_at] = extra
        return out, name

    def agent_logs(self, name: str, engine: Engine | None = None) -> str:
        result = (engine or self.node).docker("logs", name, check=False)
        return result.stdout + result.stderr

    def remove_agent(self, name: str, engine: Engine | None = None) -> None:
        (engine or self.node).docker("rm", "-f", "-v", name, check=False)
        (engine or self.node).docker("volume", "rm", "-f", f"{name}-state", check=False)
        self.agents.remove(name)

    def run_agent(self, command: str, label: str, engine: Engine | None = None) -> str:
        """Run an enrolment command as an agent container in ``engine`` (default: ``node``)."""
        target = engine or self.node
        args, name = self.adapt_command(command, label, target)
        self.agents.append(name)
        target.docker("volume", "create", "--label", f"fw-e2e={self.project}", f"{name}-state")
        sh(*args)
        log(f"agent container {name} started in {target.label}")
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
