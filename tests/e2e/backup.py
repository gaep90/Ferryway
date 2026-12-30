"""End-to-end checks of the backup (stage 6 over the stage 5 data path), part of ``./dev e2e``.

Acceptance tests of phase 1 (the specification) closed here, with real containers only:

- P4, manual part: "back up now" stops the stack, copies it (data snapshot from the node and
  metadata snapshot from the central in the same repository), restarts it and records the
  downtime; the files are checked by restoring the data snapshot with plain restic (password
  derived from the master key, as the offline recovery does) and comparing SHA-256 hashes.
- P5: the node's network cut during the copy (``docker network disconnect`` of the agent and
  of the service container): the stack restarts by itself and is stopped only once.
- P6: the agent killed during the copy, then the whole node engine killed (power loss) and
  started again: the stack restarts when the agent starts.
- P7: the central (app and proxy) stopped during the copy: the stack restarts, the outcome
  arrives when the central is back and the operation log has no gap.
- P8: with the node certificate, through the agent port, while the node has a backup in
  progress: deleting or overwriting a copy is refused.
- P9: two nodes, each with a backup in progress: neither reaches the other's repository.
- P3, data part: a revoked node can no longer read or write data.

The rounds (``rounds.py``: P4 scheduled part, P10, P11) run on the same nodes right after P4,
the restore (``restore.py``: P12, P13) and the recovery (``recovery.py``: P15, P16) last.

Fixtures (invented names and values), in two node engines of their own (``bnode``, ``bnode2``):

- ``bnode`` (node-example-c): Compose project ``fw-e2e-bapp`` (``db`` with a healthcheck and a
  named volume, ``web`` depending on it with a relative bind folder), started with the Compose
  of the agent image; a standalone container ``fw-e2e-bsingle`` with a volume.
- ``bnode2`` (node-example-d): a standalone container ``fw-e2e-dsingle`` with a volume.

The fixture containers have no restart policy, so after a node restart only the agent can
start them again (P6 would pass by itself otherwise), and a 1 s stop grace period (busybox
``sleep`` ignores SIGTERM: each stop would take Docker's 10 s).

"During the copy" is made real by slowing the node's uploads: a ``hashlimit`` rule in the
node engine's FORWARD chain drops what a container sends to the agent port above a byte rate,
and a stack whose copy is slowed keeps writing fresh random bytes until it stops (restic would
skip known data, and the first pass, with the stack running, sends all the rest).
The stacks' downtime limit is 1 minute (the smallest the API takes), which bounds a copy that
cannot reach the repository: the agent's repository-unreachable grace (5 minutes) is longer.
"""

import http.client
import io
import json
import os
import re
import secrets
import ssl
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from alertsink import AlertSink
from fwe2e import (
    AGENT_HOST,
    AGENT_NETWORK,
    BUSYBOX_IMAGE,
    DEFAULT_AGENT_IMAGE,
    Api,
    CentralDownError,
    E2EError,
    Engine,
    Stack,
    Totp,
    ensure_images,
    env,
    log,
    repo_password,
    sh,
    wait_for,
)
from stage4 import check_no_leak, install_compose, run_inventory

STEP_UP = "X-Ferryway-Totp"
RESTIC_IMAGE = "restic/restic:0.20.0"  # same pin as ./dev (py-test-data, go-integration-backup)
BACKUP_DIR = "/srv/ferryway-backup"  # folder of the local destination inside the app container
ROOT = "ferryway"  # destination root folder
BAPP = "fw-e2e-bapp"
BAPP_DIR = "/srv/fw-e2e/bapp"
BAPP_VOLUME = f"{BAPP}_dbdata"
BAPP_BIND = f"{BAPP_DIR}/files"
BSINGLE = "fw-e2e-bsingle"
DSINGLE = "fw-e2e-dsingle"
THROTTLE = "512kb/s"  # upload rate of a slowed copy
FRESH_BYTES = 24 * 1024 * 1024  # about 48 s at that rate: always running when a fault comes
FINAL = ("succeeded", "failed", "cancelled", "skipped")
SERVICE_PREFIX = "ferryway-backup-"
RESTIC = "restic --no-lock --no-cache"  # read-only mount: no lock file, no cache folder
# An invented secret in the Compose fixture's definition (P17): only the clear view of the
# definition and the stack's own containers may show it.
DEFINITION_CANARY = "e2e-def-" + secrets.token_urlsafe(18)
# A second one under an innocent name (a command argument): masking is best effort and leaves it
# visible, so the masked definition views show it too, but nothing else may (logs, alerts, other
# answers, the stores of P17).
DEFINITION_NOTE = "e2e-note-" + secrets.token_urlsafe(18)
# The answers allowed to hold DEFINITION_NOTE: a saved definition version and a comparison.
DEFINITION_VIEW = re.compile(r"^GET /stacks/[^/?]+/definitions/[^/?]+(/diff\?.*)?$")


@dataclass
class Node:
    engine: Engine
    name: str
    id: str
    agent: str  # agent container in ``engine``
    pem: "NodeFiles"


@dataclass
class NodeFiles:
    """The node's certificate, key and CA, copied out of its agent's state volume into a
    private folder (key mode 0600; never printed)."""

    dir: Path
    secrets: list[str] = field(default_factory=list)

    @property
    def cert(self) -> str:
        return str(self.dir / "cert.pem")

    @property
    def key(self) -> str:
        return str(self.dir / "key.pem")

    @property
    def ca(self) -> str:
        return str(self.dir / "ca.pem")


@dataclass
class Ctx:
    stack: Stack
    api: Api
    totp: Totp
    master_key: str
    relogin: Callable[[], None]
    secrets: list[str]  # shown once by design (setup, enrolment): checked in the logs only
    destination: str = ""
    sftp_destination: str = ""
    hidden: list[str] = field(default_factory=list)  # never in an answer nor a log
    nodes: dict[str, Node] = field(default_factory=dict)
    stacks: dict[str, str] = field(default_factory=dict)  # stack key -> id
    repos: dict[str, str] = field(default_factory=dict)  # stack key -> repository id
    alerts: AlertSink | None = None  # webhook and Telegram deliveries (P17)
    enrolment_tokens: dict[str, str] = field(default_factory=dict)  # node name -> its token


# --- fixtures ---------------------------------------------------------------------------------


def compose_file() -> str:
    return f"""# Ferryway end-to-end backup fixture (invented values).
name: {BAPP}
services:
  db:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "86400"]
    stop_grace_period: 1s
    healthcheck:
      test: ["CMD", "true"]
      interval: 2s
      timeout: 2s
      retries: 3
    volumes:
      - dbdata:/var/lib/db
  web:
    image: {BUSYBOX_IMAGE}
    command: ["sh", "-c", "exec sleep 86400", "note", "{DEFINITION_NOTE}"]
    stop_grace_period: 1s
    depends_on:
      db:
        condition: service_healthy
    environment:
      APP_TOKEN: {DEFINITION_CANARY}
    volumes:
      - ./files:/srv/files
volumes:
  dbdata:
"""


def in_volume(engine: Engine, volume: str, script: str) -> str:
    """A shell script in a throw-away busybox container with ``volume`` at /v."""
    return engine.docker(
        "run", "--rm", "--network", "none", "-v", f"{volume}:/v", BUSYBOX_IMAGE, "sh", "-c", script
    ).stdout


def hashes_of_volume(engine: Engine, volume: str) -> dict[str, str]:
    return parse_sums(in_volume(engine, volume, "cd /v && find . -type f -exec sha256sum {} +"))


def hashes_of_folder(engine: Engine, path: str) -> dict[str, str]:
    out = engine.exec("sh", "-c", f"cd {path} && find . -type f -exec sha256sum {{}} +").stdout
    return parse_sums(out)


def parse_sums(text: str) -> dict[str, str]:
    sums = {}
    for line in text.splitlines():
        digest, _, name = line.partition("  ")
        if name:
            sums[name.removeprefix("./")] = digest
    return sums


# The stack's container that mounts a fixture volume, and where.
WRITERS = {
    BAPP_VOLUME: (f"{BAPP}-db-1", "/var/lib/db"),
    f"{BSINGLE}-data": (BSINGLE, "/data"),
    f"{DSINGLE}-data": (DSINGLE, "/data"),
}


def keep_writing(engine: Engine, volume: str, size: int = FRESH_BYTES) -> None:
    """New random bytes every few seconds, written inside the stack's own container until it
    stops: the first pass (stack running) sends one version, and the copy (stack stopped) finds
    another one to send. Restic skips known data."""
    name, folder = WRITERS[volume]
    script = (
        f"cd {folder}; while :; do head -c {size} /dev/urandom > .fresh.new; "
        "mv .fresh.new fresh.bin; sleep 3; done"
    )
    engine.docker("exec", "-d", name, "sh", "-c", script)


def deploy(stack: Stack, c: Engine, d: Engine) -> None:
    log("deploying the backup fixtures")
    install_compose(c, stack.project)
    c.write_file(f"{BAPP_DIR}/compose.yaml", compose_file())
    c.write_file(f"{BAPP_BIND}/readme.txt", "bind folder of the backup fixture\n")
    c.write_file(f"{BAPP_BIND}/nested/deeper/notes.txt", "a nested file\n" * 50)
    c.exec("sh", "-c", f"head -c 300000 /dev/urandom > {BAPP_BIND}/nested/random.bin")
    c.exec("sh", "-c", f"cd {BAPP_DIR} && /usr/local/bin/docker-compose up -d --quiet-pull --wait")
    in_volume(
        c,
        BAPP_VOLUME,
        "echo 'known content of the volume' > /v/known.txt && mkdir -p /v/sub "
        "&& head -c 1048576 /dev/urandom > /v/sub/blob.bin && ln -s known.txt /v/link",
    )
    for engine, name in ((c, BSINGLE), (d, DSINGLE)):
        engine.docker(
            "run", "-d", "--name", name, "--stop-timeout", "1", "-v", f"{name}-data:/data",
            BUSYBOX_IMAGE, "sleep", "86400",
        )  # fmt: skip
        in_volume(engine, f"{name}-data", f"echo '{name} data' > /v/state.txt")


# --- nodes ------------------------------------------------------------------------------------


def start_engines(stack: Stack) -> tuple[Engine, Engine]:
    engines = (Engine(stack.project, "bnode"), Engine(stack.project, "bnode2"))
    for engine in engines:
        stack.start_engine(engine)
        engine.load(env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)
    return engines


def node_files(engine: Engine, agent: str, into: Path) -> NodeFiles:
    into.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("cert.pem", "key.pem", "ca.pem"):
            engine.docker("cp", f"{agent}:/state/{name}", tmp)
            target = into / name
            target.write_bytes((Path(tmp) / name).read_bytes())
            target.chmod(0o600)
    return NodeFiles(into, [(into / "key.pem").read_text().strip()])


def enrol(ctx: Ctx, engine: Engine, name: str, label: str, work: Path) -> Node:
    api = ctx.api
    out = api.call("POST", "/nodes/enrollment", {"name": name}, {STEP_UP: ctx.totp.next_code()})
    ctx.secrets.append(out["token"])
    ctx.enrolment_tokens[name] = out["token"]
    agent = ctx.stack.run_agent(out["command"], label, engine)

    def connected() -> dict[str, Any] | None:
        node = next((n for n in api.call("GET", "/nodes") if n["name"] == name), None)
        ok = node and node["connected"] and node["docker_reachable"] is not None
        return node if ok else None

    found = wait_for(f"{name} connected", connected, 90)
    files = node_files(engine, agent, work / label)
    ctx.hidden += files.secrets
    node = Node(engine, name, found["id"], agent, files)
    ctx.nodes[name] = node
    return node


# --- destination, stacks, operations ----------------------------------------------------------


def create_destination(ctx: Ctx) -> str:
    form = {"kind": "local", "root": ROOT, "params": {"path": BACKUP_DIR}}
    test = ctx.api.call("POST", "/destinations/test", form)
    assert test["ok"], test
    dest = ctx.api.call(
        "POST", "/destinations", {**form, "name": "local-example"}, {STEP_UP: ctx.totp.next_code()}
    )
    wait_for(
        "the destination's rclone",
        lambda: ctx.api.call("GET", f"/destinations/{dest['id']}")["process"] == "running",
        60,
    )
    log("local destination added, its rclone runs")
    return str(dest["id"])


SFTP_IMAGE = "linuxserver/openssh-server:10.3_p1-r2-ls246"  # same pin as ./dev py-test-data
SFTP_HOST = "sftp.example.test"


def create_sftp_destination(ctx: Ctx) -> str:
    """A second backend: an SFTP server on the test network (password login, host key pinned
    after the form test, as an administrator does after checking the fingerprint)."""
    password = "e2e-sftp-" + secrets.token_urlsafe(18)
    ctx.hidden.append(password)
    name = f"{ctx.stack.project}-sftp"
    environment = {**os.environ, "USER_PASSWORD": password}
    cmd = [
        "docker", "run", "-d", "--name", name, "--label", f"fw-e2e={ctx.stack.project}",
        "--network", ctx.stack.network, "--network-alias", SFTP_HOST,
        "-e", "PUID=1000", "-e", "PGID=1000", "-e", "USER_NAME=fwtest",
        "-e", "USER_PASSWORD", "-e", "PASSWORD_ACCESS=true", SFTP_IMAGE,
    ]  # fmt: skip
    subprocess.run(cmd, env=environment, capture_output=True, check=True)  # noqa: S603
    form: dict[str, Any] = {
        "kind": "sftp",
        "root": ROOT,
        "params": {"host": SFTP_HOST, "port": 2222, "user": "fwtest"},
        "secrets": {"password": password},
    }

    def tested() -> dict[str, Any] | None:
        out: dict[str, Any] = ctx.api.call("POST", "/destinations/test", form)
        return out if out["ok"] else None

    test = wait_for("the SFTP server to pass the destination test", tested, 90, every=2)
    form["params"]["host_keys"] = test["host_key"]
    dest = ctx.api.call(
        "POST", "/destinations", {**form, "name": "sftp-example"}, {STEP_UP: ctx.totp.next_code()}
    )
    wait_for(
        "the SFTP destination's rclone",
        lambda: ctx.api.call("GET", f"/destinations/{dest['id']}")["process"] == "running",
        60,
    )
    log("SFTP destination added (host key pinned), its rclone runs")
    return str(dest["id"])


def prepare_stack(ctx: Ctx, key: str, stack_id: str, destination: str) -> None:
    ctx.stacks[key] = stack_id
    ctx.api.call("PUT", f"/stacks/{stack_id}/destination", {"destination_id": destination})
    settings = {"max_downtime_minutes": 1, "health_timeout_minutes": 2}
    ctx.api.call("PUT", f"/stacks/{stack_id}/backup-settings", settings)


def op_detail(ctx: Ctx, op_id: str) -> dict[str, Any] | None:
    """The operation, or None while the central does not answer (P7)."""
    try:
        out: dict[str, Any] = ctx.api.call("GET", f"/operations/{op_id}")
        return out
    except CentralDownError:
        return None


def back_up(ctx: Ctx, key: str) -> str:
    out = ctx.api.call("POST", f"/stacks/{ctx.stacks[key]}/backup", expect=202)
    assert out["queued"] is False, out
    return str(out["operation_id"])


def wait_final(ctx: Ctx, op_id: str, timeout: float = 240) -> dict[str, Any]:
    """The operation once final and with no step left running (the central's ``metadata`` and
    ``close`` steps may still run for a moment after the agent's result made it final)."""

    def probe() -> dict[str, Any] | None:
        op = op_detail(ctx, op_id)
        if not op or op["state"] not in FINAL:
            return None
        return None if any(s["state"] == "running" for s in op["steps"]) else op

    return wait_for(f"operation {op_id} to end with every step closed", probe, timeout, every=1)


def wait_state(ctx: Ctx, op_id: str, state: str, timeout: float) -> dict[str, Any]:
    def probe() -> dict[str, Any] | None:
        op = op_detail(ctx, op_id)
        return op if op and op["state"] == state else None

    return wait_for(f"operation {op_id} {state}", probe, timeout, every=1)


def wait_copy_running(ctx: Ctx, op_id: str, timeout: float = 180, *, step: str = "copy") -> None:
    """``step`` of the backup is running: ``copy`` with the stack stopped, ``hot`` before."""

    def probe() -> bool:
        op = op_detail(ctx, op_id)
        if op and op["state"] in FINAL:
            raise E2EError(f"operation ended before the fault: {op['state']} {op['detail']}")
        steps = {s["name"]: s["state"] for s in (op or {}).get("steps", [])}
        return steps.get(step) == "running"

    wait_for(f"the step {step} of {op_id}", probe, timeout, every=0.5)


def repository_of(ctx: Ctx, key: str) -> str:
    """The stack's repository on its main destination (a second destination adds another)."""
    main = ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/destination")["destination_id"]
    found = ctx.api.call("GET", f"/repositories?stack_id={ctx.stacks[key]}")
    repos = [r for r in found if r["destination_id"] == main]
    assert len(repos) == 1, repos
    ctx.repos[key] = str(repos[0]["id"])
    return ctx.repos[key]


# --- the node engine during a backup ----------------------------------------------------------

THROTTLE_RULE = (
    "FORWARD", "-p", "tcp", "--dport", "8443", "-m", "hashlimit", "--hashlimit-above", THROTTLE,
    "--hashlimit-burst", THROTTLE.removesuffix("/s"), "--hashlimit-mode", "srcip",
    "--hashlimit-name", "fwe2e", "-j", "DROP",
)  # fmt: skip


def throttle(engine: Engine, on: bool = True) -> None:
    """Slow down what containers of ``engine`` send to the agent port (both directions of the
    agent's channel are tiny, the service container's upload is not)."""
    delete = ("docker", "exec", engine.name, "iptables", "-D", *THROTTLE_RULE)
    while sh(*delete, check=False).returncode == 0:
        pass
    if on:
        engine.exec("iptables", "-I", *THROTTLE_RULE)


def stack_containers(engine: Engine, key: str) -> dict[str, dict[str, Any]]:
    """Containers of a stack by name: status, health, start time (no environment)."""
    if key.startswith("compose:"):
        filt = f"label=com.docker.compose.project={key.removeprefix('compose:')}"
        names = engine.docker("ps", "-a", "--filter", filt, "--format", "{{.Names}}").stdout.split()
    else:
        names = [key.removeprefix("container:")]
    fmt = "{{json .State}}"
    out = {}
    for name in names:
        result = engine.docker("inspect", "-f", fmt, name, check=False)
        if result.returncode == 0:
            out[name] = json.loads(result.stdout)
    return out


def running_since(engine: Engine, key: str, after: dict[str, str]) -> bool:
    """Every container of the stack runs (healthy when it has a check) and started again
    since ``after`` (start times by name)."""
    try:
        states = stack_containers(engine, key)
    except E2EError:
        return False  # the engine is starting (P6)
    if not states or states.keys() != after.keys():
        return False
    for name, st in states.items():
        if not st["Running"] or st["StartedAt"] == after[name]:
            return False
        if "Health" in st and st["Health"]["Status"] != "healthy":
            return False
    return True


def started_at(engine: Engine, key: str) -> dict[str, str]:
    states = stack_containers(engine, key)
    assert states and all(s["Running"] for s in states.values()), states
    return {n: s["StartedAt"] for n, s in states.items()}


def service_containers(engine: Engine) -> list[str]:
    names = engine.docker("ps", "-a", "--format", "{{.Names}}", check=False).stdout.split()
    return [n for n in names if n.startswith(SERVICE_PREFIX)]


def events(engine: Engine, key: str, since: float) -> list[tuple[str, str]]:
    """(container, action) of the stop and start events of a Compose stack since ``since``."""
    project = key.removeprefix("compose:")
    out = engine.docker(
        "events", "--since", f"{since:.0f}", "--until", f"{time.time():.0f}",
        "--filter", "type=container", "--filter", f"label=com.docker.compose.project={project}",
        "--filter", "event=stop", "--filter", "event=start",
        "--format", "{{.Actor.Attributes.name}} {{.Action}}",
    ).stdout  # fmt: skip
    return [tuple(line.split(" ", 1)) for line in out.splitlines() if line]  # type: ignore[misc]


def journal_files(engine: Engine, agent: str) -> list[str]:
    """Names in the agent's journal folder (state volume), read with ``docker cp``."""
    data = subprocess.run(  # noqa: S603
        ["docker", "-H", engine.host, "cp", f"{agent}:/state/journal", "-"],  # noqa: S607
        capture_output=True,
        check=False,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return [Path(m.name).name for m in tar.getmembers() if m.isfile()]


# --- the repository, read with plain restic ---------------------------------------------------


def restic(ctx: Ctx, repo_id: str, script: str, sftp: bool = False) -> str:
    """A shell script in a throw-away restic 0.20.0 container on the test host, with the
    destination folder mounted read-only and the repository's password (derived from the
    master key like ``ferryway-recover repo-password``) in its environment only."""
    password = repo_password(ctx.master_key, repo_id)
    ctx.hidden.append(password)
    name = f"{ctx.stack.project}-restic"
    if sftp:  # the SFTP server's folder, from its container (login folder /config)
        mount = ["--volumes-from", f"{ctx.stack.project}-sftp:ro"]
        repository = f"/config/{ROOT}/repos/{repo_id}"
    else:
        mount = ["-v", f"{ctx.stack.project}_backup:{BACKUP_DIR}:ro"]
        repository = f"{BACKUP_DIR}/{ROOT}/repos/{repo_id}"
    cmd = [
        "docker", "run", "--rm", "--name", name, "--label", f"fw-e2e={ctx.stack.project}",
        "--network", "none", "-e", "RESTIC_PASSWORD", "-e", "RESTIC_REPOSITORY", *mount,
        "--tmpfs", "/restore", "--entrypoint", "sh", RESTIC_IMAGE, "-c", script,
    ]  # fmt: skip
    environment = {**os.environ, "RESTIC_PASSWORD": password, "RESTIC_REPOSITORY": repository}
    result = subprocess.run(  # noqa: S603
        cmd, env=environment, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        tail = result.stderr[-600:].replace(password, "***")
        raise E2EError(f"restic in {name} failed ({result.returncode}): {tail}")
    return result.stdout


def in_backup_folder(ctx: Ctx, script: str, *, write: bool = False) -> str:
    """A shell script in a busybox container with the destination folder at /b (read-only
    unless ``write``)."""
    mode = "rw" if write else "ro"
    return sh(
        "docker", "run", "--rm", "--name", f"{ctx.stack.project}-ls",
        "--label", f"fw-e2e={ctx.stack.project}", "--network", "none",
        "-v", f"{ctx.stack.project}_backup:/b:{mode}", BUSYBOX_IMAGE, "sh", "-c", script,
    ).stdout  # fmt: skip


# --- raw requests with a node certificate (P8, P9, P3) -----------------------------------------


def data_request(files: NodeFiles, method: str, path: str, body: bytes = b"") -> int:
    """Status of one request through the agent port with the node's certificate."""
    tls = ssl.create_default_context(cafile=files.ca)
    tls.load_cert_chain(files.cert, files.key)
    conn = http.client.HTTPSConnection(AGENT_HOST, 8443, context=tls, timeout=30)
    try:
        headers = {"Content-Type": "application/octet-stream"} if body else {}
        conn.request(method, path, body=body or None, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


# --- scenarios --------------------------------------------------------------------------------


def check_p4(ctx: Ctx, c: Node) -> str:
    """P4, manual part: run now -> stop, copy, restart, downtime; files checked with restic."""
    key = f"compose:{BAPP}"
    vol_sums = hashes_of_volume(c.engine, BAPP_VOLUME)
    bind_sums = hashes_of_folder(c.engine, BAPP_BIND)
    before = started_at(c.engine, key)
    since = time.time() - 1
    op_id = back_up(ctx, key)
    op = wait_final(ctx, op_id)
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    steps = {s["name"]: s["state"] for s in op["steps"]}
    for step in ("prepare", "hot", "stop", "copy", "start", "health"):
        assert steps.get(step) == "done", steps
    assert running_since(c.engine, key, before), stack_containers(c.engine, key)
    stops = [e for e in events(c.engine, key, since) if e[1] == "stop"]
    assert sorted(n for n, _ in stops) == sorted(before), stops
    assert op["downtime_ms"] and op["downtime_ms"] > 0, op
    copy = wait_for(
        "the copy with its metadata snapshot",
        lambda: next(
            (
                cp
                for cp in ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/copies")
                if cp["operation_id"] == op_id and cp["status"] == "ok"
            ),
            None,
        ),
        60,
    )
    assert copy["complete"] and copy["downtime_ms"] == op["downtime_ms"], copy
    assert copy["kind"] == "manual" and copy["meta_snapshot_id"], copy
    repo = repository_of(ctx, key)
    log(f"P4: backup succeeded, downtime {op['downtime_ms']} ms, stack restarted")

    # Data and metadata snapshots in the same repository, linked by the operation tag.
    snaps = json.loads(restic(ctx, repo, f"{RESTIC} snapshots --json --tag fw-op={op_id}"))
    kinds = {
        next(t.split("=", 1)[1] for t in s["tags"] if t.startswith("fw-kind=")): s for s in snaps
    }
    # The first pass is there until the next clean-up, and is no copy of the stack.
    assert sorted(kinds) in (["data", "hot", "meta"], ["data", "meta"]), [s["tags"] for s in snaps]
    assert (op["result"] or {}).get("full_check") == "first_copy", op["result"]
    assert kinds["data"]["id"] == copy["data_snapshot_id"], (kinds["data"]["id"], copy)
    assert kinds["meta"]["id"] == copy["meta_snapshot_id"], (kinds["meta"]["id"], copy)
    assert kinds["data"]["hostname"] == kinds["meta"]["hostname"] == c.id, snaps
    assert kinds["data"]["paths"] == ["/data"] and kinds["meta"]["paths"] == ["/ferryway"]
    manifest = json.loads(
        restic(ctx, repo, f"{RESTIC} dump {copy['meta_snapshot_id']} /ferryway/manifest.json")
    )
    assert manifest["data_snapshot_id"] == copy["data_snapshot_id"], "manifest: data snapshot"
    assert manifest["operation_id"] == op_id and manifest["complete"] is True, "manifest"
    items = {i["name"]: i for i in manifest["items"]}
    assert items[BAPP_VOLUME]["regular_files"] == len(vol_sums), items[BAPP_VOLUME]
    assert items[BAPP_VOLUME]["symlinks"] == 1, items[BAPP_VOLUME]
    assert items[BAPP_BIND]["regular_files"] == len(bind_sums), items[BAPP_BIND]

    # Restore the data snapshot with plain restic; compare every file.
    volume_path = f"/restore/data/volumes/{BAPP_VOLUME}"
    bind_path = f"/restore/data/binds{BAPP_BIND}"
    out = restic(
        ctx,
        repo,
        f"{RESTIC} restore {copy['data_snapshot_id']} --target /restore -q && "
        f"echo '== volume' && cd {volume_path} && find . -type f -exec sha256sum {{}} + && "
        f"echo '== bind' && cd {bind_path} && find . -type f -exec sha256sum {{}} +",
    )
    restored_vol, _, restored_bind = out.partition("== bind\n")
    assert parse_sums(restored_vol.split("== volume\n", 1)[1]) == vol_sums, "volume differs"
    assert parse_sums(restored_bind) == bind_sums, "bind folder differs"
    log(
        f"P4: data + metadata snapshots tagged fw-op, manifest matches the copy, "
        f"{len(vol_sums) + len(bind_sums)} files restored with plain restic, same SHA-256"
    )
    return op_id


def check_p8_p9_p3_p5(ctx: Ctx, c: Node, d: Node) -> None:
    """One window with both nodes backing up (slowed): P8 and P9 through the agent port with the
    node certificates, P3 (revoke node D), then P5 on node C's copy (network cut)."""
    ckey, dkey = f"compose:{BAPP}", f"container:{DSINGLE}"
    rc = repository_of(ctx, ckey)
    dest = ctx.destination
    # The newest live copy (the P4 copy may already be forgotten by the round's retention).
    p4_copy = next(
        cp for cp in ctx.api.call("GET", f"/stacks/{ctx.stacks[ckey]}/copies")
        if cp["status"] == "ok"
    )  # fmt: skip
    keep_writing(c.engine, BAPP_VOLUME)
    keep_writing(d.engine, f"{DSINGLE}-data")
    throttle(c.engine)
    throttle(d.engine)
    c_before = started_at(c.engine, ckey)
    d_before = started_at(d.engine, dkey)
    since = time.time() - 1
    # Node D first: both send the same amount, so its stack is stopped before node C's and each
    # fault below finds its own node copying. P8 and P9 only need a backup in progress, which
    # the first pass already is.
    d_op = back_up(ctx, dkey)
    wait_copy_running(ctx, d_op, step="hot")
    c_op = back_up(ctx, ckey)
    wait_copy_running(ctx, c_op, step="hot")
    rd = repository_of(ctx, dkey)

    # Positive controls: each node reads its own repository while its backup runs.
    assert data_request(c.pem, "GET", f"/repo/{dest}/{rc}/config") == 200
    assert data_request(d.pem, "GET", f"/repo/{dest}/{rd}/config") == 200

    # P8: delete or overwrite an existing copy -> refused; the files are unchanged.
    snap_file = f"{ROOT}/repos/{rc}/snapshots/{p4_copy['data_snapshot_id']}"
    pack = in_backup_folder(ctx, f"find /b/{ROOT}/repos/{rc}/data -type f | head -n 1").strip()
    assert pack, "no pack file in the repository"
    pack_rel = pack.removeprefix(f"/b/{ROOT}/repos/{rc}/")
    pack_name = pack.rsplit("/", 1)[1]
    sums_before = in_backup_folder(ctx, f"sha256sum /b/{snap_file} {pack}")
    for method, path, body in (
        ("DELETE", f"snapshots/{p4_copy['data_snapshot_id']}", b""),
        ("DELETE", pack_rel, b""),
        ("DELETE", f"data/{pack_name}", b""),
        ("POST", f"snapshots/{p4_copy['data_snapshot_id']}", b"{}"),
        ("POST", f"data/{pack_name}", b"overwrite"),
        ("POST", "config", b"overwrite"),
        ("DELETE", "config", b""),
        ("DELETE", "", b""),
    ):
        status = data_request(c.pem, method, f"/repo/{dest}/{rc}/{path}", body)
        assert status in (403, 405), f"{method} {path.split('/')[0]}: {status}"
    assert in_backup_folder(ctx, f"sha256sum /b/{snap_file} {pack}") == sums_before
    log("P8: node C, backup in progress: delete and overwrite of a copy refused, files unchanged")

    # P9: neither node reaches the other's repository, not even with its own backup running.
    for files, repo in ((d.pem, rc), (c.pem, rd)):
        assert data_request(files, "GET", f"/repo/{dest}/{repo}/config") == 403
        assert data_request(files, "GET", f"/repo/{dest}/{repo}/snapshots/") == 403
    log("P9: nodes C and D, both backing up: each refused on the other's repository")

    # P3, data part: revoke node D during its copy; it reads and writes nothing more.
    wait_copy_running(ctx, d_op)
    ctx.api.call("POST", f"/nodes/{d.id}/revoke", {"name": d.name}, {STEP_UP: ctx.totp.next_code()})
    assert data_request(d.pem, "GET", f"/repo/{dest}/{rd}/config") == 403
    assert data_request(d.pem, "GET", f"/repo/{dest}/{rd}/snapshots/") == 403
    fake = secrets.token_hex(32)
    assert data_request(d.pem, "POST", f"/repo/{dest}/{rd}/data/{fake}", b"x" * 64) == 403
    assert data_request(d.pem, "POST", f"/repo/{dest}/{rd}/locks/{fake}", b"{}") == 403
    gone = in_backup_folder(ctx, f"find /b/{ROOT}/repos/{rd} -name {fake}").strip()
    assert not gone, "a revoked node wrote a file"
    node = next(n for n in ctx.api.call("GET", "/nodes") if n["id"] == d.id)
    assert node["status"] == "revoked" and not node["connected"], node
    log("P3: revoked node D: reads and writes refused, channel closed")

    # P5: cut node C's network during the copy (agent and service container).
    wait_copy_running(ctx, c_op)
    service = f"{SERVICE_PREFIX}{c_op}"
    cut_at = time.monotonic()
    for name in (c.agent, service):
        c.engine.docker("network", "disconnect", "-f", AGENT_NETWORK, name)
    log("P5: node C's agent and service container cut from the network during the copy")
    wait_for(
        "node C's stack to restart by itself",
        lambda: running_since(c.engine, ckey, c_before),
        240,
        every=1,
    )
    log(f"P5: stack restarted by itself {time.monotonic() - cut_at:.0f}s after the cut")
    wait_state(ctx, c_op, "unknown", 150)
    c.engine.docker("network", "connect", AGENT_NETWORK, c.agent)
    op = wait_final(ctx, c_op, 240)
    assert op["state"] == "failed", (op["state"], op["failure_reason"])
    result = op["result"] or {}
    assert result.get("stack_touched") is True, result
    seen = events(c.engine, ckey, since)
    for name in c_before:
        actions = [a for n, a in seen if n == name]
        assert actions == ["stop", "start"], (name, actions)
    ops = ctx.api.call("GET", f"/operations?stack_id={ctx.stacks[ckey]}&type=backup")["items"]
    assert [o["id"] for o in ops if o["created_at"] >= op["created_at"]] == [c_op], ops
    assert journal_files(c.engine, c.agent).count(f"{c_op}.json") == 1
    log(
        f"P5: outcome {op['failure_reason']} after the reconnection, the stack stopped and "
        "started once, one operation"
    )
    wait_for(
        "revoked node D's stack to restart by itself",
        lambda: running_since(d.engine, dkey, d_before),
        240,
        every=1,
    )
    log("P3: the revoked node's agent restarted its stack anyway (guaranteed restart)")


def check_p6(ctx: Ctx, c: Node) -> None:
    """P6: the agent killed during a copy, then the node engine (power loss)."""
    key = f"compose:{BAPP}"
    for what in ("agent", "node"):
        keep_writing(c.engine, BAPP_VOLUME)
        throttle(c.engine)
        before = started_at(c.engine, key)
        op_id = back_up(ctx, key)
        wait_copy_running(ctx, op_id)
        if what == "agent":
            # Killed, not stopped: no graceful restart by the agent itself. Docker may start
            # it again by its restart policy before the explicit start below.
            c.engine.docker("kill", c.agent)
            c.engine.docker("start", c.agent)
        else:
            sh("docker", "kill", c.engine.name)
            sh("docker", "start", c.engine.name)
        log(f"P6: {what} killed during the copy and started again")
        wait_for(
            "the stack restarted when the agent started",
            lambda before=before: running_since(c.engine, key, before),
            240,
            every=1,
        )
        op = wait_final(ctx, op_id, 240)
        assert op["state"] == "failed" and op["failure_reason"] == "interrupted", (
            op["state"],
            op["failure_reason"],
        )
        assert not [n for n in service_containers(c.engine) if op_id in n]
        log(f"P6 ({what}): stack restarted at agent start, outcome interrupted, no leftovers")


def check_p7(ctx: Ctx, c: Node) -> None:
    """P7: the central stopped during the copy; the outcome arrives when it is back."""
    key = f"compose:{BAPP}"
    keep_writing(c.engine, BAPP_VOLUME)
    throttle(c.engine)
    before = started_at(c.engine, key)
    op_id = back_up(ctx, key)
    wait_copy_running(ctx, op_id)
    ctx.stack.compose("stop", "-t", "10", "app", "caddy")
    log("P7: central (app and proxy) stopped during the copy")
    wait_for(
        "the stack to restart with the central off",
        lambda: running_since(c.engine, key, before),
        240,
        every=1,
    )
    start_central(ctx)
    op = wait_final(ctx, op_id, 240)
    assert op["state"] == "failed" and (op["result"] or {}).get("stack_touched"), (
        op["state"],
        op["failure_reason"],
    )

    def complete_log() -> list[int] | None:
        page = ctx.api.call("GET", f"/operations/{op_id}/logs?limit=1000")
        seqs = [line["seq"] for line in page["lines"]]
        return seqs if page["finished"] and seqs == list(range(1, len(seqs) + 1)) else None

    seqs = wait_for("the complete operation log", complete_log, 60, every=1)
    log(f"P7: outcome {op['failure_reason']} after the central came back, log 1..{len(seqs)}")
    throttle(c.engine, on=False)


def start_central(ctx: Ctx) -> None:
    """Start the app and the proxy again (stopped by a test) and sign in again if the session
    did not survive the restart."""
    ctx.stack.compose("start", "app", "caddy")

    def answers() -> bool:
        try:
            ctx.api.call("GET", "/setup/status")
        except CentralDownError:
            return False
        return True

    wait_for("the central to answer", answers, 120, every=1)
    try:
        ctx.api.call("GET", "/auth/me")
    except CentralDownError:
        raise
    except E2EError:
        ctx.relogin()  # the session did not survive the restart


def wait_nodes_connected(ctx: Ctx, nodes: list[Node], timeout: float = 120) -> None:
    def probe() -> bool:
        by_id = {n["id"]: n for n in ctx.api.call("GET", "/nodes")}
        return all(by_id[n.id]["connected"] for n in nodes)

    wait_for(f"{', '.join(n.name for n in nodes)} connected again", probe, timeout, every=1)


def check_after_faults(ctx: Ctx, c: Node) -> None:
    """After every fault: a normal copy of the same stack succeeds (stale locks of killed
    restic runs do not block it) and plain ``restic check`` finds the repository sound; the
    standalone container's copy on the SFTP destination restores with plain restic."""
    key = f"compose:{BAPP}"
    throttle(c.engine, on=False)
    before = started_at(c.engine, key)
    op = wait_final(ctx, back_up(ctx, key))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    assert running_since(c.engine, key, before)
    out = restic(ctx, ctx.repos[key], f"{RESTIC} check && {RESTIC} list locks | wc -l")
    log(f"after the faults: copy succeeded, restic check passed ({out.split()[-1]} locks left)")

    skey = f"container:{BSINGLE}"
    sums = hashes_of_volume(c.engine, f"{BSINGLE}-data")
    op = wait_final(ctx, back_up(ctx, skey))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    copy = ctx.api.call("GET", f"/stacks/{ctx.stacks[skey]}/copies")[0]
    repo = repository_of(ctx, skey)
    path = f"/restore/data/volumes/{BSINGLE}-data"
    out = restic(
        ctx,
        repo,
        f"{RESTIC} restore {copy['data_snapshot_id']} --target /restore -q && "
        f"cd {path} && find . -type f -exec sha256sum {{}} +",
        sftp=True,
    )
    assert parse_sums(out) == sums, "the standalone container's volume differs"
    log("SFTP: standalone container copied, restored with plain restic, same SHA-256")


def leak_values(ctx: Ctx) -> list[str]:
    """Every planted, derived or one-time secret of the run (``check_leaks``, ``sweep``)."""
    return [
        *ctx.hidden,
        *(repo_password(ctx.master_key, r) for r in ctx.repos.values()),
        *ctx.secrets,
        ctx.master_key,
        ctx.master_key.replace("-", ""),
        DEFINITION_NOTE,
    ]


def check_leaks(ctx: Ctx, full_run: bool) -> None:
    """Repository passwords, node keys, the SFTP password, the rounds' ping addresses, the
    alert channels' secrets and the Portainer key never in an API answer or a log; the master
    key and the one-time secrets of setup and enrolment never in a log; none of them, nor the
    definition canary, in a delivered alert (``alertsink``). The definition note (a value
    masking leaves visible) only in the answers of the definition views."""
    values = [*ctx.hidden, *(repo_password(ctx.master_key, r) for r in ctx.repos.values())]
    ctx.api.call("GET", "/audit?limit=500")
    for stack_id in ctx.stacks.values():
        for op in ctx.api.call("GET", f"/operations?stack_id={stack_id}")["items"]:
            ctx.api.call("GET", f"/operations/{op['id']}/logs?limit=1000")
        ctx.api.call("GET", f"/stacks/{stack_id}/schedules")
        ctx.api.call("GET", f"/stacks/{stack_id}/claims")
    for schedule in ctx.api.call("GET", "/schedules"):
        ctx.api.call("GET", f"/schedules/{schedule['id']}")
    for run in ctx.api.call("GET", "/schedule-runs?limit=200"):
        ctx.api.call("GET", f"/schedule-runs/{run['id']}")
    for restore in ctx.api.call("GET", "/restores?limit=200"):
        ctx.api.call("GET", f"/restores/{restore['id']}")
    for state in ("open", "closed"):
        for alert in ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]:
            ctx.api.call("GET", f"/alerts/{alert['id']}")
    for where, text in ctx.api.answers:
        check_no_leak(f"the answer of {where}", text, values)
        if not DEFINITION_VIEW.match(where):
            check_no_leak(f"the answer of {where}", text, [DEFINITION_NOTE])
    values = leak_values(ctx)
    central = (ctx.stack.container("app"), ctx.stack.container("caddy"))
    texts = {n: ctx.stack.logs(n) for n in central}
    for node in ctx.nodes.values():
        texts[node.agent] = ctx.stack.agent_logs(node.agent, node.engine)
    for name, text in texts.items():
        check_no_leak(f"the log of {name}", text, values)
    if ctx.alerts is not None:
        ctx.alerts.check(values, full_run)
    answers = len(ctx.api.answers)
    log(f"backup: no password, key or ping address in {answers} answers, {len(texts)} logs")


def test_backup(
    stack: Stack,
    api: Api,
    totp: Totp,
    master_key: str,
    relogin: Callable[[], None],
    extra: list[str],
) -> None:
    """Backup, rounds, restore, migration and recovery. ``FW_E2E_PART=rounds``, ``restore``,
    ``restore-test``, ``second-destination``, ``migration``, ``routes``, ``portainer-backup``
    or ``recovery`` (development only) runs the setup and only that part; ``portainer`` runs the
    restore, after stage 4."""
    import migration  # here: migration, recovery, restore and rounds import this module
    import portainer_backup
    import recovery
    import restore
    import restoretest
    import rounds
    import seconddest
    import sweep

    part = os.environ.get("FW_E2E_PART", "")
    if part == "portainer":  # stage 4 ran first; of the backup test only the restore (P13)
        part = "restore"

    def runs(*alone: str) -> bool:
        """This piece runs in the whole test, or when its part was asked for."""
        return part in ("", "backup", *alone)

    ensure_images(RESTIC_IMAGE, SFTP_IMAGE)
    ctx = Ctx(stack, api, totp, master_key, relogin, extra)
    ctx.hidden.append(DEFINITION_CANARY)
    # Stage 4 points the agent image at its Portainer registry; the shown commands of this part
    # must name the default image again (``Stack.adapt_command`` replaces it with this build).
    image = {"agent_image": DEFAULT_AGENT_IMAGE}
    api.call("PATCH", "/settings/nodes", image, {STEP_UP: totp.next_code()})
    c_engine, d_engine = start_engines(stack)
    deploy(stack, c_engine, d_engine)
    with tempfile.TemporaryDirectory() as work:
        c = enrol(ctx, c_engine, "node-example-c", "agent-c", Path(work))
        d = enrol(ctx, d_engine, "node-example-d", "agent-d", Path(work))
        # P17: the inspect of every service container while it lives (read by the sweep).
        inspector = sweep.ServiceInspector(ctx)
        inspector.start()
        ctx.destination = create_destination(ctx)
        ctx.sftp_destination = create_sftp_destination(ctx)
        assert stack.relay is not None
        ctx.alerts = AlertSink(stack.relay.address)
        ctx.alerts.install(ctx)
        found = run_inventory(api, c.id) | run_inventory(api, d.id)
        for key, dest in (
            (f"compose:{BAPP}", ctx.destination),
            (f"container:{BSINGLE}", ctx.sftp_destination),
            (f"container:{DSINGLE}", ctx.destination),
        ):
            assert key in found, sorted(found)
            prepare_stack(ctx, key, found[key]["id"], dest)
        restoretest.switch_off(ctx)
        if runs("rounds"):
            check_p4(ctx, c)
            # Both nodes still connected: P3 below revokes node D.
            rounds.test_rounds(ctx, c, d)
        if runs():
            check_p8_p9_p3_p5(ctx, c, d)
            check_p6(ctx, c)
            check_p7(ctx, c)
            check_after_faults(ctx, c)
        if runs("restore-test"):
            # Phase 3; before mode 3 moves the stack away.
            restoretest.test_restore_test(ctx, c)
        if runs("second-destination", "recovery"):
            seconddest.test_second_destination(ctx, c)
        if runs("restore"):
            # Mode 3 moves the Compose stack off node C.
            restore.test_restore(ctx, c, Path(work))
        if runs("migration", "routes"):
            # Phase 2, on two nodes of its own (F and G, one Portainer).
            migration.test_migration(ctx, Path(work))
        if runs("portainer-backup"):
            if part == "portainer-backup":
                # Alone, no other part backs a stack up: the sweep needs its service containers.
                key = f"container:{BSINGLE}"
                op = wait_final(ctx, back_up(ctx, key))
                assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
                repository_of(ctx, key)
            # Phase 2, on a node of its own (P, with its Portainer).
            portainer_backup.test_portainer_backup(ctx, Path(work))
        if runs("recovery"):
            # Last: the central's database is deleted and rebuilt from the catalog copy.
            recovery.test_recovery(ctx, full_run=not part)
        # S11: the collectors of the stage 12 design the parts above do not have, the crawl
        # of every GET route included (its answers join the ones check_leaks scans).
        sweep.run(ctx, inspector, full_run=not part)
        check_leaks(ctx, full_run=not part)
        ctx.alerts.close()
