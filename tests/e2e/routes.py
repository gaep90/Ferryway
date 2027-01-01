"""End-to-end checks of the migration routes between Docker and Portainer nodes, and of the pause
of Portainer's Git updates (docs/dev/phase2-portainer-design.md, 1.3 to 1.8), part of
``./dev e2e`` (``migration.py``), on a real Portainer: ``FW_PORTAINER_VERSION=2.39`` for the
older line. Nodes F and G are environments of one Portainer CE; node H, made here, and node C
have Docker only.

``fw-e2e-gapp`` is a Portainer stack from a Git repository that asks for a login: two Compose
files, environment values, a webhook, the one minute polling, an access rule. The controls come
first: a push and the webhook, or a push and the polling, start it again when it was stopped by
hand. Then:

- R5: node F to node G with a port taken on node G after the checks, so that Portainer's start
  fails there. The final copy is slowed down: while the stack is stopped, a push, a webhook call
  and more than a minute of polling start nothing. The switch is undone: same containers on node
  F, the record back on its environment, the updates put back and working there.
- R4: the switch. Same Portainer id, Git link, webhook, access rule and values, identical data.
- "Back to the old node" with the data written on node G, then once more to the confirmation: a
  push redeploys on node G only. The first moves download the image from node G's registry; this
  one finds it stopped and the image missing, and copies the image from node F.
- R3: node G to node H (Docker only): the agent recreates it and writes no Compose file. While
  it waits for the confirmation a push, the webhook and the polling do not start the old stack.
- ``fw-e2e-rapp``, a second Git stack, is restored on node H: the same proof on its old stack,
  whose updates stay paused as long as it exists.
- R1, R2: ``fw-e2e-dapp``, plain Compose with a ``.env``: node C to node H, both Docker, then to
  node F, where Portainer creates it with the same values.
- R6: a second Portainer CE in node H's engine: ``fw-e2e-dapp`` becomes a new stack there, and
  the first Portainer deletes its own only after the confirmation.

``RunWatch`` follows the Docker events of both engines: a stack never runs on two nodes, not for
a moment."""

import json
import secrets
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backup import (
    STEP_UP,
    Ctx,
    Node,
    back_up,
    enrol,
    hashes_of_volume,
    in_volume,
    prepare_stack,
    stack_containers,
    throttle,
    wait_final,
)
from fwe2e import BUSYBOX_IMAGE, Engine, ensure_images, env, log, sh, wait_for
from fwportainer import Portainer
from gitserver import GIT_USER, GitServer
from migration import (
    SETTLED,
    accept_yellow,
    brief,
    check_again,
    get,
    precopy,
    row,
    rows,
    switch,
    volume_exists,
    wait_state,
)
from restore import copy_of, healthy, make_plan, register_portainer, run_plan
from stage4 import (
    REGISTRY_IMAGE,
    detail,
    install_compose,
    run_inventory,
    wait_read_done,
)

GAPP = "fw-e2e-gapp"
GPORT = 18081
RAPP = "fw-e2e-rapp"
DAPP = "fw-e2e-dapp"
DAPP_DIR = "/srv/fw-e2e/dapp"
IMAGE = "localhost:5000/fw-e2e/busybox:1"  # Portainer's Git redeploy always pulls
POLL = "1m"
QUIET = 75.0  # seconds: longer than a whole polling interval
SLOW_BYTES = 56 * 1024 * 1024  # about 110 s at the slowed rate: a polling fits in the final copy
REVISION = "example.test.revision"


def key(name: str) -> str:
    return f"compose:{name}"


# --- fixtures ---------------------------------------------------------------------------------


def git_files(revision: str, port: int | None) -> dict[str, str]:
    """Two Compose files: ``app`` appends a line a second, ``side`` comes from the second."""
    ports = f'\n    ports: ["{port}:80"]' if port else ""
    service = f"""    image: {IMAGE}
    pull_policy: always
    restart: always
    stop_grace_period: 1s
    labels:
      {REVISION}: "{revision}"
"""
    first = f"""# Ferryway end-to-end Git fixture (invented values).
services:
  app:
{service}    command: ["sh", "-c", "while sleep 1; do cat /proc/uptime >> /data/ticks.log; done"]
    environment:
      GREETING: ${{GREETING}}
      APP_TOKEN: ${{APP_TOKEN}}{ports}
    volumes:
      - gdata:/data
volumes:
  gdata:
"""
    second = f"""services:
  side:
{service}    command: ["sleep", "86400"]
"""
    return {"docker-compose.yml": first, "more/side.yml": second}


def dapp_compose() -> str:
    return f"""# Ferryway end-to-end fixture (invented values): Portainer can express it.
name: {DAPP}
services:
  app:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "86400"]
    restart: always
    stop_grace_period: 1s
    environment:
      GREETING: ${{GREETING}}
    volumes:
      - ddata:/data
volumes:
  ddata:
"""


@dataclass
class GitStack:
    """A Portainer stack from Git and what must stay of it."""

    lab: "Lab"
    name: str
    port: int | None = None
    scheme: str = ""  # how Portainer signed in to the Git server when it made the stack
    hook: str = field(default="", repr=False)
    sid: int = 0
    revision: int = 0
    values: dict[str, str] = field(default_factory=dict, repr=False)
    before: dict[str, Any] = field(default_factory=dict, repr=False)

    def push(self) -> str:
        self.revision += 1
        text = str(self.revision)
        self.lab.git.commit(self.name, git_files(text, self.port), f"revision {text}")
        return text

    def call_webhook(self) -> int:
        return self.lab.portainer.webhook(self.hook)

    def record(self) -> dict[str, Any]:
        return self.lab.portainer.stack(self.sid)

    def facts(self) -> dict[str, Any]:
        """What a move must keep. Compared, never printed: :meth:`changed` names the fields."""
        r = self.record()
        git = r["GitConfig"]
        auto = r["AutoUpdate"] or {}
        login = git["Authentication"] or {}
        control = r["ResourceControl"] or {}
        return {
            "id": r["Id"],
            "name": r["Name"],
            "url": git["URL"],
            "reference": git["ReferenceName"],
            "file": git["ConfigFilePath"],
            "entry_point": r["EntryPoint"],
            "more_files": r["AdditionalFiles"],
            "tls_skip": git["TLSSkipVerify"],
            "user": login.get("Username"),
            "login_kind": login.get("AuthorizationType"),
            "source": r.get("GitSourceId"),
            "webhook": auto.get("Webhook"),
            "interval": auto.get("Interval"),
            "force": (auto.get("ForceUpdate"), auto.get("ForcePullImage")),
            "values": sorted((e["name"], e["value"]) for e in r["Env"] or []),
            "users": [a["UserId"] for a in control.get("UserAccesses") or []],
            "admins_only": control.get("AdministratorsOnly"),
        }

    def changed(self) -> list[str]:
        now = self.facts()
        return [k for k, v in self.before.items() if now[k] != v]


@dataclass
class Lab:
    ctx: Ctx
    git: GitServer
    portainer: Portainer
    f: Node
    g: Node
    h: Node
    env_f: int
    env_g: int


def start_registry(engine: Engine) -> None:
    """``IMAGE`` on ``localhost:5000`` of an engine, as every node has it."""
    engine.load(REGISTRY_IMAGE)
    engine.docker(
        "run", "-d", "--name", "fw-e2e-registry", "--restart", "always",
        "-p", "127.0.0.1:5000:5000", REGISTRY_IMAGE,
    )  # fmt: skip
    engine.docker("tag", BUSYBOX_IMAGE, IMAGE)
    wait_for(
        f"the registry in {engine.label}",
        lambda: engine.docker("push", "-q", IMAGE, check=False).returncode == 0,
        60,
        every=1,
    )


def set_up(
    ctx: Ctx, work: Path, f: Node, g: Node, portainer: Portainer, env_f: int, env_g: int
) -> Lab:
    ensure_images(REGISTRY_IMAGE)
    engine = ctx.stack.start_engine(Engine(ctx.stack.project, "mnode3"))
    engine.load(env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)
    h = enrol(ctx, engine, "node-example-h", "agent-h", work)
    for node in (f, g, h):
        start_registry(node.engine)
    assert ctx.stack.relay is not None
    git = GitServer(ctx.stack.relay.address)
    ctx.hidden.append(git.password)
    return Lab(ctx, git, portainer, f, g, h, env_f, env_g)


def deploy_git(lab: Lab, name: str, port: int | None) -> GitStack:
    """The Git stack on node F, known to Ferryway, with a destination and an access rule."""
    ctx = lab.ctx
    stack = GitStack(lab, name, port)
    stack.hook = str(uuid.uuid4())
    stack.values = {"GREETING": "hello", "APP_TOKEN": "e2e-app-" + secrets.token_urlsafe(18)}
    ctx.hidden += [stack.hook, stack.values["APP_TOKEN"]]
    stack.push()
    body = {
        "Name": name,
        "RepositoryURL": lab.git.url(name),
        "RepositoryReferenceName": "refs/heads/main",
        "ComposeFile": "docker-compose.yml",
        "AdditionalFiles": ["more/side.yml"],
        "RepositoryAuthentication": True,
        "RepositoryUsername": GIT_USER,
        "RepositoryPassword": lab.git.password,
        "Env": [{"name": k, "value": v} for k, v in stack.values.items()],
        "Webhook": stack.hook,
    }
    stack.sid = lab.portainer.create_git_stack(lab.env_f, body, POLL)
    if not lab.portainer.sources:
        # 2.39 has two kinds of login, and only this call sets the one with a token.
        lab.portainer.use_token(stack.sid, GIT_USER, lab.git.password)
    stack.scheme = lab.git.schemes[-1]
    assert stack.scheme == ("Basic" if lab.portainer.sources else "Bearer"), stack.scheme
    lab.portainer.allow_user(stack.sid, f"{name}-user")
    stack.before = stack.facts()
    assert stack.before["webhook"] and stack.before["interval"], "no automatic updates"
    assert stack.before["user"] and stack.before["users"], "no login, or no access rule"
    f = lab.f
    wait_for(f"{name} on node F", lambda: healthy(f.engine, key(name)), 60, every=1)
    in_volume(f.engine, f"{name}_gdata", "mkdir -p /v/sub && echo known > /v/sub/known.txt")
    found = wait_for(
        f"{name} in node F's inventory",
        lambda: (stacks := run_inventory(ctx.api, f.id)).get(key(name)) and stacks,
        90,
        every=3,
    )
    prepare(ctx, name, str(found[key(name)]["id"]))
    st = detail(ctx.api, ctx.stacks[key(name)])
    assert st["kind"] == "portainer" and st["portainer_stack_id"] == stack.sid, st["kind"]
    return stack


def prepare(ctx: Ctx, name: str, stack_id: str) -> None:
    prepare_stack(ctx, key(name), stack_id, ctx.destination)
    settings = {"max_downtime_minutes": 10, "health_timeout_minutes": 1}
    ctx.api.call("PUT", f"/stacks/{stack_id}/backup-settings", settings)
    ctx.api.call("PATCH", f"/stacks/{stack_id}", {"has_database": False})
    wait_read_done(ctx.api, stack_id)


# --- observations -----------------------------------------------------------------------------


class RunWatch:
    """The start and end of every container of one Compose project, from the event streams of
    several engines (one kernel, one clock). ``both`` holds the moments with containers running
    on more than one of them."""

    def __init__(self, engines: dict[str, Engine], project: str) -> None:
        self.engines = engines
        self.project = project
        self.events: list[tuple[int, str, str, str]] = []  # time (ns), node, action, container
        self._lock = threading.Lock()
        self._filters = (
            "--filter", "type=container", "--filter", f"label=com.docker.compose.project={project}",
            "--filter", "event=start", "--filter", "event=die",
        )  # fmt: skip
        self.first = {label: self.now(label) for label in engines}
        since = time.time()
        self._streams = {label: self._follow(label, e, since) for label, e in engines.items()}

    def now(self, label: str) -> set[str]:
        """The containers of the project that run on a node, asked now."""
        out = self.engines[label].docker(
            "ps", "-q", "--no-trunc", "--filter", f"label=com.docker.compose.project={self.project}"
        )
        return set(out.stdout.split())

    def _follow(self, label: str, engine: Engine, since: float) -> "subprocess.Popen[str]":
        stream = subprocess.Popen(  # noqa: S603
            ["docker", "-H", engine.host, "events", "--since", f"{since:.9f}",  # noqa: S607
             "--format", "{{json .}}", *self._filters],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )  # fmt: skip

        def read() -> None:
            assert stream.stdout is not None
            for line in stream.stdout:
                e = json.loads(line)
                with self._lock:
                    self.events.append((e["timeNano"], label, e["Action"], e["Actor"]["ID"]))

        threading.Thread(target=read, daemon=True, name=f"events-{label}").start()
        return stream

    def seen(self) -> list[tuple[int, str, str, str]]:
        """Every event so far, in order. A stream that ended would hide a start."""
        dead = [label for label, s in self._streams.items() if s.poll() is not None]
        assert not dead, f"the event stream of {dead} ended"
        with self._lock:
            return sorted(self.events)

    def starts(self, label: str, since: int = 0) -> int:
        return sum(1 for t, n, a, _ in self.seen() if n == label and a == "start" and t >= since)

    def both(self) -> list[str]:
        running = {label: set(ids) for label, ids in self.first.items()}
        out = []
        for at, label, action, cid in self.seen():
            (running[label].add if action == "start" else running[label].discard)(cid)
            nodes = [n for n, ids in running.items() if ids]
            if len(nodes) > 1:
                out.append(f"{at / 1e9:.3f} {nodes}")
        return out

    def check(self, what: str) -> None:
        for label in self.engines:  # the streams say what Docker says now
            wait_for(
                f"the events of node {label}",
                lambda label=label: self._running(label) == self.now(label),
                10,
            )
        both = self.both()
        assert not both, f"{self.project} ran on two nodes ({what}): {both[:3]}"

    def _running(self, label: str) -> set[str]:
        running = set(self.first[label])
        for _, n, action, cid in self.seen():
            if n == label:
                (running.add if action == "start" else running.discard)(cid)
        return running

    def close(self) -> None:
        for stream in self._streams.values():
            stream.terminate()
            stream.wait(10)


def ids_of(engine: Engine, name: str) -> dict[str, str]:
    filt = f"label=com.docker.compose.project={name}"
    fmt = "{{.Names}} {{.ID}}"
    out = engine.docker("ps", "-a", "--no-trunc", "--filter", filt, "--format", fmt).stdout
    return dict(line.split() for line in out.splitlines() if line.strip())


def revisions(engine: Engine, name: str) -> set[str]:
    """The revision label of the running containers of a stack."""
    filt = f"label=com.docker.compose.project={name}"
    fmt = f'{{{{.Label "{REVISION}"}}}}'
    return set(engine.docker("ps", "--filter", filt, "--format", fmt).stdout.split())


def runs_revision(engine: Engine, name: str, revision: str) -> bool:
    return bool(healthy(engine, key(name))) and revisions(engine, name) == {revision}


def data_of(engine: Engine, name: str) -> dict[str, str]:
    out = hashes_of_volume(engine, f"{name}_gdata")
    out.pop("ticks.log", None)  # it grows: compared apart
    return out


def lines_of(engine: Engine, name: str) -> list[str]:
    return in_volume(engine, f"{name}_gdata", "cat /v/ticks.log").splitlines()


def values_on(engine: Engine, name: str) -> dict[str, str]:
    """The environment of ``app``. Holds a planted secret: compared, never printed."""
    fmt = "{{range .Config.Env}}{{println .}}{{end}}"
    out = engine.docker("inspect", "-f", fmt, f"{name}-app-1").stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def updates_state(ctx: Ctx, mid: str) -> str | None:
    found = get(ctx, mid)["updates"]
    return str(found["state"]) if found else None


def quiet_while(seconds: float, what: str, fine: Any) -> None:
    """``fine`` at every look during the whole time (a wait on the wall clock: the polling's)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        assert fine(), what
        time.sleep(1)


# --- the Git stack: R4 and R5 -----------------------------------------------------------------


def check_controls(lab: Lab, stack: GitStack) -> None:
    """Without Ferryway a Git update does start a stopped stack: by webhook and by polling."""
    f = lab.f.engine

    def stop() -> None:
        for name in ids_of(f, stack.name):
            f.docker("update", "--restart", "no", name)
            f.docker("stop", "-t", "1", name)

    stop()
    pushed = stack.push()
    status = stack.call_webhook()
    assert 200 <= status < 300, f"the webhook answers {status}"
    wait_for("the webhook to start the stack", lambda: runs_revision(f, stack.name, pushed), 60)
    stop()
    pushed = stack.push()
    wait_for("the polling to start the stack", lambda: runs_revision(f, stack.name, pushed), 150)
    wait_for("the record settled", lambda: stack.record()["Status"] == 1, 60)
    log("control: a push with a webhook call, or with the polling alone, starts a stopped stack")


def check_updates_back(lab: Lab, stack: GitStack, mid: str, node: Node, environment: int) -> None:
    """The updates are put back and work: the webhook redeploys from the locked repository."""
    ctx = lab.ctx
    wait_for("the updates put back", lambda: updates_state(ctx, mid) == "restored", 60, every=1)
    assert not stack.changed(), f"changed in Portainer: {stack.changed()}"
    # A push made during the pause may be deployed at once by the polling: Status 3 meanwhile.
    wait_for("the record settled", lambda: stack.record()["Status"] != 3, 60)
    record = stack.record()
    assert (record["EndpointId"], record["Status"]) == (environment, 1), record["Status"]
    asked = len(lab.git.schemes)
    pushed = stack.push()
    status = stack.call_webhook()
    assert 200 <= status < 300, f"the webhook put back answers {status}"
    wait_for(
        f"the push deployed on {node.name}",
        lambda: runs_revision(node.engine, stack.name, pushed),
        90,
    )
    used = set(lab.git.schemes[asked:])
    # 2.39 asks for the last commit with Basic whatever the stack says, and clones with the
    # stack's kind (``api/git/update/update.go`` of 2.39.9).
    assert stack.scheme in used, f"signed in with {used or 'nothing'}, before {stack.scheme}"
    wait_for("the record settled", lambda: stack.record()["Status"] == 1, 60)
    env_now = values_on(node.engine, stack.name)
    assert all(env_now.get(k) == v for k, v in stack.values.items()), "environment values changed"
    log(f"Git updates put back: a push and the webhook redeploy on {node.name} ({stack.scheme})")


def check_paused(lab: Lab, stack: GitStack, watch: RunWatch, node: str, seconds: float) -> None:
    """A push, the webhook and a whole interval of the polling start nothing on ``node``."""
    since = time.time_ns()
    before = watch.starts(node)
    stack.push()
    status = stack.call_webhook()
    assert status == 404, f"the webhook of a paused stack answers {status}"
    quiet_while(
        seconds,
        f"a Git update started {stack.name} on node {node}",
        lambda: watch.starts(node, since) == 0 and not watch.now(node),
    )
    assert watch.starts(node) == before


def check_failed_move(lab: Lab, stack: GitStack, watch: RunWatch, mid: str) -> None:
    """R5: Portainer's start fails on node G, after Git updates fired at the stopped stack."""
    ctx, f, g = lab.ctx, lab.f, lab.g
    old = ids_of(f.engine, stack.name)
    since = time.time_ns()
    # Written once, after the pre-copy: the final copy, with the stack stopped, has it to upload.
    in_volume(f.engine, f"{stack.name}_gdata", f"head -c {SLOW_BYTES} /dev/urandom > /v/fresh.bin")
    throttle(f.engine)
    try:
        switch(ctx, mid, stack.name)
        wait_for(
            "the final copy of the stopped stack",
            lambda: (
                not watch.now("F")
                and any(
                    s["name"] == "final_copy" and s["state"] == "running"
                    for s in get(ctx, mid)["steps"]
                )
            ),
            120,
        )
        assert updates_state(ctx, mid) == "suspended"
        # After the checks and the pre-copy: only Portainer's start meets it.
        sh("docker", "exec", "-d", g.engine.name, "nc", "-l", "-p", str(GPORT))
        check_paused(lab, stack, watch, "F", QUIET)
        steps = {s["name"]: s["state"] for s in get(ctx, mid)["steps"]}
        assert steps["final_copy"] == "running", f"the copy ended too early: {steps}"
    finally:
        throttle(f.engine, on=False)
    m = wait_state(ctx, mid, ("rolled_back",), 600, stop=(*SETTLED, "precopied"))
    assert m["failure_reason"] == "recreate_failed", brief(m)
    sh("docker", "exec", g.engine.name, "pkill", "-f", f"nc -l -p {GPORT}", check=False)
    wait_for("the stack on node F again", lambda: healthy(f.engine, key(stack.name)), 60)
    # The first starts are the old containers': a push was waiting, and once the updates are put
    # back the polling may deploy it at any time.
    started = [cid for at, n, a, cid in watch.seen() if (n, a) == ("F", "start") and at >= since]
    assert set(started[: len(old)]) == set(old.values()), "not the old containers on node F"
    assert not ids_of(g.engine, stack.name), "containers left on node G"
    check_updates_back(lab, stack, mid, f, lab.env_f)
    watch.check("switch undone")
    log("R5: Portainer's start failed on node G -> back on node F, no Git update started it")


def switched(lab: Lab, stack: GitStack, watch: RunWatch, mid: str) -> dict[str, Any]:
    """R4: the switch, with what the move keeps and the pause that goes on."""
    ctx, f, g = lab.ctx, lab.f, lab.g
    accept_yellow(ctx, mid)
    switch(ctx, mid, stack.name)
    m = wait_state(ctx, mid, ("pending_confirmation",), 600, stop=SETTLED)
    assert m["route"] == "portainer_move", (m["route"], m["route_reason"])
    assert m["updates"] == {"state": "suspended", "kinds": ["webhook", "polling"]}, m["updates"]
    st = detail(ctx.api, ctx.stacks[key(stack.name)])
    assert (st["node_id"], st["portainer_stack_id"]) == (g.id, stack.sid), st["node_id"]
    assert healthy(g.engine, key(stack.name)), brief(m)
    record = stack.record()
    assert record["EndpointId"] == lab.env_g, record["EndpointId"]
    left = [k for k in stack.changed() if k not in ("webhook", "interval", "force")]
    assert not left, f"changed in Portainer: {left}"
    assert values_on(g.engine, stack.name) | stack.values == values_on(g.engine, stack.name)
    assert not watch.now("F"), "the old stack runs"
    assert data_of(g.engine, stack.name) == data_of(f.engine, stack.name), "the data differ"
    old = lines_of(f.engine, stack.name)
    assert old and lines_of(g.engine, stack.name)[: len(old)] == old, "lines are missing"
    watch.check("switch")
    return m


def check_git_move(lab: Lab, stack: GitStack) -> None:
    ctx, f, g = lab.ctx, lab.f, lab.g
    stack_id = ctx.stacks[key(stack.name)]
    watch = RunWatch({"F": f.engine, "G": g.engine}, stack.name)
    try:
        check_controls(lab, stack)
        run_inventory(ctx.api, f.id)
        targets = ctx.api.call("GET", f"/migrations/targets?stack_id={stack_id}")
        way = {t["node_id"]: t["route"] for t in targets["targets"]}
        assert way[g.id] == "portainer_move" and way[lab.h.id] == "agent", way
        # First with the images from the registry: Portainer's own start, which downloads them.
        body = {"stack_id": stack_id, "target_node_id": g.id, "images_from": "registry"}
        mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
        m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
        assert rows(m).get("recreate.portainer_move") == "green", rows(m)
        paused = row(m, "recreate.updates_suspended")["params"]["items"]
        assert paused == ["webhook", "updates"], paused
        precopy(ctx, mid)
        accept_yellow(ctx, mid)
        check_failed_move(lab, stack, watch, mid)

        run_inventory(ctx.api, f.id)
        # The pushes changed the definition: the switch wants a pre-copy of the new one.
        check_again(ctx, mid, "rolled_back")
        precopy(ctx, mid)
        ids = ids_of(f.engine, stack.name)
        switched(lab, stack, watch, mid)
        assert ids_of(f.engine, stack.name) == ids, "the old containers changed"
        assert stack.call_webhook() == 404, "the webhook works before the confirmation"
        log("R4: moved by Portainer: same id, Git link, webhook, access rule, values and data")

        in_volume(g.engine, f"{stack.name}_gdata", "echo 'from node G' > /v/written-on-g.txt")
        headers = {STEP_UP: ctx.totp.next_code()}
        back = {"name": stack.name, "copy_first": True}
        ctx.api.call("POST", f"/migrations/{mid}/return", back, headers, expect=202)
        bad = ("pending_confirmation", "rollback_failed")
        m = wait_state(ctx, mid, ("returned",), 600, stop=bad)
        assert not m["failure_reason"], brief(m)
        wait_for("the stack on node F again", lambda: healthy(f.engine, key(stack.name)), 60)
        data = data_of(f.engine, stack.name)
        assert "written-on-g.txt" in data and data == data_of(g.engine, stack.name), sorted(data)
        last = lines_of(g.engine, stack.name)
        assert last and lines_of(f.engine, stack.name)[: len(last)] == last, "lines are missing"
        check_updates_back(lab, stack, mid, f, lab.env_f)
        watch.check("return")
        log("back to node F after a move, with the data written on node G")

        headers = {STEP_UP: ctx.totp.next_code()}
        name = {"name": stack.name}
        ctx.api.call("POST", f"/migrations/{mid}/remove-prepared", name, headers, expect=202)
        wait_for("node G cleared", lambda: not ids_of(g.engine, stack.name), 120, every=1)
        wait_state(ctx, mid, ("returned",), 60)
        run_inventory(ctx.api, f.id)
        # Then as by default: node G has neither the image nor a registry that gives it, and the
        # definition asks for a download at every start.
        g.engine.docker("rmi", "-f", IMAGE)
        g.engine.docker("stop", "fw-e2e-registry")
        body = {"stack_id": stack_id, "target_node_id": g.id}
        mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
        m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
        assert m["choices"]["images_from"] == "old_node", m["choices"]
        assert rows(m).get("images.copy") == "green", rows(m)
        precopy(ctx, mid)
        m = switched(lab, stack, watch, mid)
        assert m["route_reason"] == "insists_on_download", m["route_reason"]
        log("moved with the old node's image, without a registry, in spite of pull_policy: always")
        g.engine.docker("start", "fw-e2e-registry")
        in_volume(g.engine, f"{stack.name}_gdata", "echo 'kept' > /v/before-confirm.txt")
        confirm(ctx, mid, stack.name)
        assert not ids_of(f.engine, stack.name), "old containers left on node F"
        assert not volume_exists(f.engine, f"{stack.name}_gdata"), "old volume left on node F"
        assert "before-confirm.txt" in data_of(g.engine, stack.name)
        before = watch.starts("F")
        check_updates_back(lab, stack, mid, g, lab.env_g)
        assert watch.starts("F") == before, "a push started something on node F"
        watch.check("confirmation")
        log("moved and confirmed: a push redeploys on node G only")
    finally:
        watch.close()


def confirm(ctx: Ctx, mid: str, name: str) -> None:
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/confirm", {"name": name}, headers, expect=202)
    wait_state(ctx, mid, ("closed",), 600, stop=("failed",))


# --- R3 and the restore -----------------------------------------------------------------------


def check_leave_portainer(lab: Lab, stack: GitStack, other: GitStack) -> None:
    """R3: Portainer to Docker. ``other``, restored on node H meanwhile, shares the wait."""
    ctx, g, h = lab.ctx, lab.g, lab.h
    stack_id = ctx.stacks[key(stack.name)]
    run_inventory(ctx.api, g.id)
    watch = RunWatch({"G": g.engine, "H": h.engine}, stack.name)
    watch_other = RunWatch({"F": lab.f.engine, "H": h.engine}, other.name)
    try:
        body = {"stack_id": stack_id, "target_node_id": h.id}
        mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
        m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
        lost = row(m, "recreate.leaves_portainer")
        assert lost["level"] == "yellow", lost
        assert lost["params"]["items"] == ["git", "webhook", "updates", "access"], lost["params"]
        precopy(ctx, mid)
        accept_yellow(ctx, mid)
        switch(ctx, mid, stack.name)
        m = wait_state(ctx, mid, ("pending_confirmation",), 600, stop=SETTLED)
        how = (m["route"], m["route_reason"])
        assert how == ("agent_description", "leaves_portainer"), brief(m)
        assert healthy(h.engine, key(stack.name)), brief(m)
        env_now = values_on(h.engine, stack.name)
        assert all(env_now.get(k) == v for k, v in stack.values.items()), "values changed"
        assert data_of(h.engine, stack.name) == data_of(g.engine, stack.name), "the data differ"
        written = h.engine.exec(
            "find", "/", "-xdev", "(", "-name", "docker-compose*.y*ml", "-o", "-name", "side.yml",
            ")", "-not", "-path", "/proc/*",
        ).stdout.split()  # fmt: skip
        assert not written, f"Compose files written on node H: {written}"

        rid = restore_git(lab, other)
        old, other_old = ids_of(g.engine, stack.name), ids_of(lab.f.engine, other.name)
        other_since = time.time_ns()
        other.push()
        assert other.call_webhook() == 404, "the webhook of the restored stack's old one works"
        check_paused(lab, stack, watch, "G", QUIET)
        assert watch_other.starts("F", other_since) == 0 and not watch_other.now("F")
        assert ids_of(g.engine, stack.name) == old and ids_of(lab.f.engine, other.name) == other_old
        assert updates_state(ctx, mid) == "suspended"
        found = ctx.api.call("GET", f"/restores/{rid}")["updates"]
        assert found == {"state": "suspended", "kinds": ["webhook", "polling"]}, found
        watch.check("Portainer to Docker")
        watch_other.check("restore on another node")
        log("R3: recreated on a Docker node, no Compose file written; restore: old stack paused")
        log("5: a push, the webhook and the polling started neither old stack")

        assert stack.record()["EndpointId"] == lab.env_g, "the old record moved"
        confirm(ctx, mid, stack.name)
        lab.portainer.call("GET", f"/api/stacks/{stack.sid}", expect=(404,))
        assert not ids_of(g.engine, stack.name), "old containers left on node G"
        wait_for("the updates dropped", lambda: updates_state(ctx, mid) == "dropped", 30)
        assert healthy(h.engine, key(stack.name))
        log("R3: confirmed: the old Portainer stack is deleted, its updates are not put back")

        # The old stack removed in Portainer: nothing is left to put the updates back to.
        lab.portainer.call("DELETE", f"/api/stacks/{other.sid}?endpointId={lab.env_f}")
        run_inventory(ctx.api, lab.f.id)
        wait_for(
            "the updates of the removed stack dropped",
            lambda: ctx.api.call("GET", f"/restores/{rid}")["updates"]["state"] == "dropped",
            60,
            every=1,
        )
        log("restore: the old stack removed in Portainer -> nothing is put back")
    finally:
        watch.close()
        watch_other.close()


def restore_git(lab: Lab, stack: GitStack) -> str:
    ctx = lab.ctx
    op_id = back_up(ctx, key(stack.name))
    done = wait_final(ctx, op_id)
    assert done["state"] == "succeeded", (done["state"], done["failure_reason"])
    copy = copy_of(ctx, key(stack.name), op_id)
    plan = make_plan(ctx, key(stack.name), copy["id"], "full_stack", lab.h.id)
    r = run_plan(ctx, plan, stack.name)
    assert r["switched_at"], r["failure_reason"]
    wait_for("the restored stack", lambda: healthy(lab.h.engine, key(stack.name)), 60, every=1)
    assert not any(s["Running"] for s in stack_containers(lab.f.engine, key(stack.name)).values())
    return str(plan["id"])


# --- Docker nodes: R1, R2, R6 -----------------------------------------------------------------


def move_dapp(lab: Lab, old: Node, new: Node, want: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """``fw-e2e-dapp`` up to the confirmation. ``want``: check rows and their level."""
    ctx = lab.ctx
    watch = RunWatch({"old": old.engine, "new": new.engine}, DAPP)
    try:
        run_inventory(ctx.api, old.id)
        body = {"stack_id": ctx.stacks[key(DAPP)], "target_node_id": new.id}
        mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
        m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
        found = {r: lvl for r, lvl in rows(m).items() if r.startswith("recreate.")}
        assert found == want, found
        precopy(ctx, mid)
        accept_yellow(ctx, mid)
        in_volume(old.engine, f"{DAPP}_ddata", f"echo {new.name} >> /v/late.txt")
        switch(ctx, mid, DAPP)
        m = wait_state(ctx, mid, ("pending_confirmation",), 600, stop=SETTLED)
        assert healthy(new.engine, key(DAPP)), brief(m)
        there = hashes_of_volume(new.engine, f"{DAPP}_ddata")
        assert "late.txt" in there and there == hashes_of_volume(old.engine, f"{DAPP}_ddata")
        assert values_on(new.engine, DAPP)["GREETING"] == "hello from .env"
        assert m["updates"] is None, m["updates"]
        watch.check(f"{old.name} to {new.name}")
        return mid, m
    finally:
        watch.close()


def dapp_records(portainer: Portainer) -> list[dict[str, Any]]:
    return [s for s in portainer.call("GET", "/api/stacks") if s["Name"] == DAPP]


def check_docker_routes(lab: Lab, c: Node) -> None:
    ctx, f, h = lab.ctx, lab.f, lab.h
    c.engine.write_file(f"{DAPP_DIR}/compose.yaml", dapp_compose())
    c.engine.write_file(f"{DAPP_DIR}/.env", "GREETING=hello from .env\n")
    c.engine.exec("sh", "-c", f"cd {DAPP_DIR} && /usr/local/bin/docker-compose up -d --wait")
    in_volume(c.engine, f"{DAPP}_ddata", "echo known > /v/known.txt")
    prepare(ctx, DAPP, str(run_inventory(ctx.api, c.id)[key(DAPP)]["id"]))

    mid, m = move_dapp(lab, c, h, {"recreate.agent": "green"})
    assert m["route"] == "agent_compose", (m["route"], m["route_reason"])
    confirm(ctx, mid, DAPP)
    assert not ids_of(c.engine, DAPP), "old containers left on node C"
    log("R1: Docker to Docker: Compose file and .env, same data, confirmed")

    install_compose(h.engine, ctx.stack.project)
    wait_read_done(ctx.api, ctx.stacks[key(DAPP)])
    mid, m = move_dapp(lab, h, f, {})
    assert m["route"] == "portainer", (m["route"], m["route_reason"])
    made = dapp_records(lab.portainer)
    assert [s["EndpointId"] for s in made] == [lab.env_f], len(made)
    st = detail(ctx.api, ctx.stacks[key(DAPP)])
    assert (st["node_id"], st["portainer_stack_id"]) == (f.id, made[0]["Id"]), st["node_id"]
    confirm(ctx, mid, DAPP)
    assert not ids_of(h.engine, DAPP), "old containers left on node H"
    h.engine.exec("test", "-f", f"{DAPP_DIR}/compose.yaml")
    log("R2: Docker to Portainer: a Portainer stack with the same values, old files kept")

    second, _endpoint = register_portainer(ctx, h, "portainer-example-h")
    mid, m = move_dapp(lab, f, h, {"recreate.portainer_new_stack": "yellow"})
    assert m["route"] == "portainer", (m["route"], m["route_reason"])
    assert len(dapp_records(second)) == 1 and len(dapp_records(lab.portainer)) == 1
    confirm(ctx, mid, DAPP)
    assert len(dapp_records(second)) == 1 and not dapp_records(lab.portainer)
    assert not ids_of(f.engine, DAPP), "old containers left on node F"
    log("R6: a new stack in the second Portainer, the old one deleted after the confirmation")


def sweep(ctx: Ctx) -> None:
    """Every answer of the new calls is read once more, for the search of secrets at the end."""
    for m in ctx.api.call("GET", "/migrations?limit=100")["items"]:
        ctx.api.call("GET", f"/migrations/{m['id']}")
    for stack_id in ctx.stacks.values():
        ctx.api.call("GET", f"/migrations/targets?stack_id={stack_id}")
    for name in (GAPP, RAPP):
        stack_id = ctx.stacks[key(name)]
        for d in ctx.api.call("GET", f"/stacks/{stack_id}/definitions"):
            ctx.api.call("GET", f"/stacks/{stack_id}/definitions/{d['version']}")
        for op in ctx.api.call("GET", f"/operations?stack_id={stack_id}&limit=100")["items"]:
            ctx.api.call("GET", f"/operations/{op['id']}")


def test_routes(
    ctx: Ctx, work: Path, f: Node, g: Node, portainer: Portainer, env_f: int, env_g: int
) -> None:
    t0 = time.monotonic()
    lab = set_up(ctx, work, f, g, portainer, env_f, env_g)
    try:
        gapp = deploy_git(lab, GAPP, GPORT)
        check_git_move(lab, gapp)
        rapp = deploy_git(lab, RAPP, None)
        check_leave_portainer(lab, gapp, rapp)
        check_docker_routes(lab, ctx.nodes["node-example-c"])
        sweep(ctx)
        log(f"Git server: {len(lab.git.schemes)} requests signed in, {lab.git.refused} without")
    finally:
        lab.git.close()
    log(f"route checks took {time.monotonic() - t0:.0f}s")
