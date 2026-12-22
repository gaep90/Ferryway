"""End-to-end checks of the stack migration (phase 2), part of ``./dev e2e`` (``backup.py``).

The phase 2 proofs of the specification, with real containers only, on one Compose stack that
moves from node F to node G (two node engines of their own, ``mnode`` and ``mnode2``):

- M3: a port of the stack held on node G blocks the migration at the checks (red
  ``ports.taken``, the pre-copy refused) while the stack keeps running on node F.
- M1: the stack has a database: no hot copy is ever made (no ``fw-copy=precopy`` snapshot in
  the repository, the pre-copy is a cold stage 6 backup); files written after the pre-copy
  arrive through the final copy, and the volume and bind folder on node G are identical to
  the stopped ones on node F (SHA-256, type, mode, owner, time, links).
- M4: a forced error during the switch (the health check of ``web`` needs a file that the
  test creates on node F only) rolls back by itself: the stack runs healthy on node F again
  with its restart policies back, node G has no container of it but keeps the filled volume,
  and the ``migration_rolled_back`` alert is raised. Once the file exists on node G the same
  migration switches.
- M2: ``edge`` has a fixed address on a macvlan network (RFC 5737 range, parent ``eth0`` of
  each engine, both on the test network's bridge): sampled twice a second on both engines
  through both switches, the address is never on two running containers; the address probe
  ran on node G before each create.
- M6: the image of ``db`` was made on node F (``docker commit``, never pullable); it is copied
  through the repository, loaded on node G, and the stack starts there.
- M5: node F's engine restarted after the switch (the daemon, so the agent too): the old
  containers stay stopped with policy "no", with no start event since the restart, while a
  control container with policy ``always`` stopped by hand does start again.
- M7: a round made before the migration runs on node G into the same repository; the copies
  made on node F are still listed.
- M8: until the confirmation nothing is deleted on node F (same container ids, the volume
  with its files, the network, the Portainer stack; no ``stack.remove`` sent there); after
  it the old containers, volume and Portainer stack are gone, the bind folder is kept.

Both nodes are environments of one Portainer CE (the server in node G's engine, local
environment; a Portainer Agent in node F's engine, agent environment), as migration requires.
The stack is created through Portainer on node F, so the switch takes the Portainer route.
A second stack that Portainer cannot express only goes through the checks (agent route).
"""

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backup import (
    STEP_UP,
    Ctx,
    Node,
    back_up,
    enrol,
    in_volume,
    prepare_stack,
    repository_of,
    restic,
    stack_containers,
    started_at,
    wait_final,
)
from fwe2e import BUSYBOX_IMAGE, ApiError, E2EError, Engine, ensure_images, env, log, sh, wait_for
from fwportainer import Portainer, start_agent
from restore import Tree, assert_same, folder_tree, healthy, volume_tree
from rounds import ALL_DAYS, RUN_FINAL, round_time
from stage4 import detail, install_compose, run_inventory, wait_read_done

MAPP = "fw-e2e-mapp"
KEY = f"compose:{MAPP}"
MAPP_VOLUME = f"{MAPP}_mdata"
MAPP_DIR = "/srv/fw-e2e/mapp"
MAPP_WWW = f"{MAPP_DIR}/www"
# The health check of ``web`` reads this folder (a system path: never copied); the test
# creates the file on each node by hand.
MARKER_DIR = "/run/fw-e2e-mapp"
LOCAL_IMAGE = "fw-e2e-local/mdb:1"  # made on node F only, never pullable
PORT = 18080
MACVLAN = "fw-e2e-mnet"
MACVLAN_SUBNET = "192.0.2.0/24"  # RFC 5737
FIXED_IP = "192.0.2.10"
CONTROL = "fw-e2e-control"  # restart policy "always", stopped by hand (M5 positive control)
PORTAINER_INSTANCE = "portainer-example-g"
AAPP = "fw-e2e-aapp"
AAPP_DIR = "/srv/fw-e2e/aapp"
AAPP_COMPOSE = f"""# Ferryway end-to-end fixture (invented values): not expressible in Portainer.
services:
  app:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "86400"]
    restart: always
    stop_grace_period: 1s
    env_file: app.env
    volumes:
      - adata:/data
volumes:
  adata:
"""
SETTLED = ("pending_confirmation", "rolled_back", "rollback_failed", "failed", "cancelled")


def mapp_compose() -> str:
    return f"""# Ferryway end-to-end migration fixture (invented values).
services:
  db:
    image: {LOCAL_IMAGE}
    command: ["sleep", "86400"]
    restart: always
    stop_grace_period: 1s
    healthcheck:
      test: ["CMD", "true"]
      interval: 2s
      timeout: 2s
      retries: 3
    volumes:
      - mdata:/var/lib/db
  web:
    image: {BUSYBOX_IMAGE}
    command: ["httpd", "-f", "-p", "80", "-h", "/srv/www"]
    restart: always
    stop_grace_period: 1s
    ports:
      - "{PORT}:80"
    healthcheck:
      test: ["CMD", "test", "-e", "/marker/ok"]
      interval: 2s
      timeout: 2s
      retries: 2
    volumes:
      - {MAPP_WWW}:/srv/www
      - {MARKER_DIR}:/marker:ro
  edge:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "86400"]
    restart: always
    stop_grace_period: 1s
    networks:
      mnet:
        ipv4_address: {FIXED_IP}
volumes:
  mdata:
networks:
  mnet:
    name: {MACVLAN}
    external: true
"""


# --- nodes, Portainer, fixture ----------------------------------------------------------------


def start_nodes(ctx: Ctx, work: Path) -> tuple[Node, Node, Portainer, int, int]:
    """Nodes F and G, each in its own engine, and one Portainer CE with both as environments:
    the server in G's engine (local environment) and a Portainer Agent in F's (agent
    environment, restart policy ``always``, so it is back after F's restart)."""
    f_engine, g_engine = Engine(ctx.stack.project, "mnode"), Engine(ctx.stack.project, "mnode2")
    for engine in (f_engine, g_engine):
        ctx.stack.start_engine(engine)
        engine.load(env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)
    portainer = Portainer(g_engine)
    ensure_images(portainer.image, portainer.agent_image)
    agent_url = start_agent(f_engine, portainer.version)
    portainer.start()
    ctx.hidden += [portainer.api_key, portainer.password]
    local_env = portainer.add_local_environment("fw-e2e-local-g")
    agent_env = portainer.add_agent_environment("fw-e2e-agent-f", agent_url)
    portainer.wait_environment_up(local_env)
    portainer.wait_environment_up(agent_env)
    f = enrol(ctx, f_engine, "node-example-f", "agent-f", work)
    g = enrol(ctx, g_engine, "node-example-g", "agent-g", work)
    cert = ctx.api.call("POST", "/portainer-instances/certificate", {"url": portainer.url})
    body = {
        "name": PORTAINER_INSTANCE,
        "url": portainer.url,
        "api_key": portainer.api_key,
        "pinned_cert_pem": cert["pem"],
    }
    ctx.api.call("POST", "/portainer-instances", body, {STEP_UP: ctx.totp.next_code()})
    for node, endpoint in ((f, agent_env), (g, local_env)):

        def linked(node: Node = node) -> dict[str, Any] | None:
            n = next(n for n in ctx.api.call("GET", "/nodes") if n["id"] == node.id)
            return n if n["portainer_match"] == "matched" else None

        found = wait_for(f"{node.name} linked to its Portainer environment", linked, 90, every=2)
        assert found["portainer_endpoint_id"] == endpoint, (node.name, found)
    log("nodes F and G enrolled, both environments of one Portainer CE (agent and local)")
    return f, g, portainer, agent_env, local_env


def deploy(ctx: Ctx, f: Node, portainer: Portainer, agent_env: int) -> str:
    """The stack on node F, created through Portainer; returns its id in Ferryway."""
    e = f.engine
    # A locally made image: a busybox container with a file, committed (never pullable).
    e.docker("run", "--name", "fw-e2e-build", BUSYBOX_IMAGE, "sh", "-c", "echo made > /made.txt")
    e.docker("commit", "fw-e2e-build", LOCAL_IMAGE)
    e.docker("rm", "fw-e2e-build")
    e.docker(
        "network", "create", "-d", "macvlan", "--subnet", MACVLAN_SUBNET,
        "--gateway", "192.0.2.1", "--ip-range", "192.0.2.128/25",
        "--aux-address", "reserved=192.0.2.2", "-o", "parent=eth0", MACVLAN,
    )  # fmt: skip
    e.write_file(f"{MAPP_WWW}/index.html", "<p>migration fixture</p>\n")
    e.write_file(f"{MAPP_WWW}/nested/deeper/notes.txt", "a nested file\n" * 40)
    e.exec("sh", "-c", f"head -c 200000 /dev/urandom > {MAPP_WWW}/nested/random.bin")
    e.exec("sh", "-c", f"mkdir -p {MARKER_DIR} && touch {MARKER_DIR}/ok")
    # M5 positive control: policy "always", stopped by hand, comes back with the daemon.
    e.docker("run", "-d", "--name", CONTROL, "--restart", "always", BUSYBOX_IMAGE, "sleep", "1d")
    e.docker("stop", "-t", "1", CONTROL)
    portainer.create_stack(agent_env, MAPP, mapp_compose(), {})
    wait_for("the stack healthy on node F", lambda: healthy(e, KEY), 120, every=1)
    in_volume(
        e,
        MAPP_VOLUME,
        "echo 'database files' > /v/known.txt && mkdir -p /v/sub "
        "&& head -c 1048576 /dev/urandom > /v/sub/blob.bin && ln -s known.txt /v/link",
    )
    found = wait_for(
        "the Portainer stack in node F's inventory",
        lambda: (stacks := run_inventory(ctx.api, f.id)).get(KEY) and stacks,
        90,
        every=3,
    )
    stack_id = str(found[KEY]["id"])
    prepare_stack(ctx, KEY, stack_id, ctx.destination)
    # Room for the final copy; a failing health check gives up after a minute.
    settings = {"max_downtime_minutes": 10, "health_timeout_minutes": 1}
    ctx.api.call("PUT", f"/stacks/{stack_id}/backup-settings", settings)
    out = ctx.api.call("PATCH", f"/stacks/{stack_id}", {"has_database": True})
    assert out["has_database"] is True, out
    st = wait_read_done(ctx.api, stack_id)
    assert st["kind"] == "portainer", st["kind"]
    log(f"{MAPP} created through Portainer on node F (database, local image, port, macvlan)")
    return stack_id


# --- migration helpers ------------------------------------------------------------------------


def get(ctx: Ctx, mid: str) -> dict[str, Any]:
    out: dict[str, Any] = ctx.api.call("GET", f"/migrations/{mid}")
    return out


def brief(m: dict[str, Any]) -> str:
    steps = [(s["name"], s["state"], s["message"]) for s in m["steps"]]
    children = [(c["type"], c["state"], c["failure_reason"]) for c in m["children"]]
    red = [rid for rid, lvl in rows(m).items() if lvl == "red"]
    return (
        f"state {m['state']} ({m['failure_reason']} at {m['failure_step']}), red {red}, "
        f"steps {steps}, children {children}"
    )


def rows(m: dict[str, Any]) -> dict[str, str]:
    return {f"{c['check']}.{c['outcome']}": c["level"] for c in m["checks"]}


def row(m: dict[str, Any], rid: str) -> dict[str, Any]:
    return next(c for c in m["checks"] if f"{c['check']}.{c['outcome']}" == rid)


def wait_state(
    ctx: Ctx, mid: str, want: tuple[str, ...], timeout: float, stop: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The migration once in one of ``want`` with its checks done and no step running; a
    state of ``stop`` fails at once."""

    def probe() -> dict[str, Any] | None:
        m = get(ctx, mid)
        if m["state"] in stop and m["state"] not in want:
            raise E2EError(f"migration ended {brief(m)}")
        busy = m["checks_pending"] or any(s["state"] == "running" for s in m["steps"])
        return m if m["state"] in want and not busy else None

    try:
        return wait_for(f"the migration {'/'.join(want)}", probe, timeout, every=1)
    except E2EError as err:
        if "timed out" in str(err):
            raise E2EError(f"{err}: {brief(get(ctx, mid))}") from None
        raise


def check_again(ctx: Ctx, mid: str, state: str) -> dict[str, Any]:
    ctx.api.call("POST", f"/migrations/{mid}/check", expect=202)
    return wait_state(ctx, mid, (state,), 300, stop=("failed", "cancelled"))


def accept_yellow(ctx: Ctx, mid: str) -> dict[str, Any]:
    m = get(ctx, mid)
    red = [rid for rid, lvl in rows(m).items() if lvl == "red"]
    assert not red, [(c["check"], c["outcome"], c["params"]) for c in m["checks"] if red]
    yellow = sorted(rid for rid, lvl in rows(m).items() if lvl == "yellow")
    out: dict[str, Any] = ctx.api.call(
        "PATCH", f"/migrations/{mid}", {"choices": {"accepted": yellow}}
    )
    assert sorted(out["choices"]["accepted"]) == yellow, (out["choices"], yellow)
    return out


def switch(ctx: Ctx, mid: str, name: str) -> None:
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/switch", {"name": name}, headers, expect=202)


# --- observations -----------------------------------------------------------------------------


class AddressSampler:
    """Twice a second, the running containers that hold ``FIXED_IP`` on each engine (M2)."""

    def __init__(self, engines: dict[str, Engine]) -> None:
        self.engines = engines
        self.seen: dict[str, int] = dict.fromkeys(engines, 0)
        self.both: list[str] = []
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="address-sampler", daemon=True)
        self._thread.start()

    def holders(self, engine: Engine) -> list[str]:
        out = engine.docker(
            "network", "inspect", "-f",
            "{{range .Containers}}{{.Name}} {{.IPv4Address}};{{end}}", MACVLAN, check=False,
        )  # fmt: skip
        if out.returncode != 0:
            return []  # the network is not there (yet, or any more)
        entries = [e.strip() for e in out.stdout.split(";") if e.strip()]
        return [e.split()[0] for e in entries if e.split()[-1].split("/")[0] == FIXED_IP]

    def _run(self) -> None:
        while not self._stop.is_set():
            found = {label: self.holders(e) for label, e in self.engines.items()}
            self.samples += 1
            for label, names in found.items():
                self.seen[label] += bool(names)
            if all(found.values()):
                self.both.append(f"{datetime.now(UTC).isoformat()} {found}")
            self._stop.wait(0.5)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(10)


def container_ids(engine: Engine) -> dict[str, str]:
    lines = engine.docker(
        "ps", "-a", "--filter", f"label=com.docker.compose.project={MAPP}", "--format",
        "{{.Names}} {{.ID}}",
    ).stdout.splitlines()  # fmt: skip
    out = {}
    for line in lines:
        if line.strip():
            name, cid = line.split()
            out[name] = cid
    return out


def policies(engine: Engine) -> dict[str, str]:
    return {
        name: engine.docker(
            "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", name
        ).stdout.strip()
        for name in container_ids(engine)
    }


def portainer_stacks(portainer: Portainer, endpoint: int) -> list[dict[str, Any]]:
    return [
        s for s in portainer.call("GET", "/api/stacks")
        if s["Name"] == MAPP and s["EndpointId"] == endpoint
    ]  # fmt: skip


def volume_exists(engine: Engine, name: str) -> bool:
    return engine.docker("volume", "inspect", name, check=False).returncode == 0


def removals_on(ctx: Ctx, stack_id: str, node_id: str) -> list[dict[str, Any]]:
    """``stack.remove`` operations of the stack sent to a node."""
    page = ctx.api.call("GET", f"/operations?stack_id={stack_id}&type=stack.remove&limit=100")
    return [op for op in page["items"] if op["node_id"] == node_id]


def rolled_back_alert(ctx: Ctx, mid: str) -> dict[str, Any] | None:
    for state in ("open", "closed"):
        for a in ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]:
            if a["event"] == "migration_rolled_back" and MAPP in json.dumps(a["params"]):
                return dict(a)
    return None


# --- scenario ---------------------------------------------------------------------------------


def check_m3(ctx: Ctx, f: Node, g: Node, stack_id: str) -> str:
    """M3: a port of the stack taken on node G is red at the checks; nothing starts."""
    before = started_at(f.engine, KEY)
    # A plain listener on the node's host (the engine container), not a container.
    sh("docker", "exec", "-d", g.engine.name, "nc", "-l", "-p", str(PORT))
    wait_for(
        f"the listener on port {PORT} of node G",
        lambda: f":{PORT:04X} " in g.engine.exec("cat", "/proc/net/tcp", "/proc/net/tcp6").stdout,
        20,
    )
    body = {"stack_id": stack_id, "target_node_id": g.id}
    targets = ctx.api.call("GET", f"/migrations/targets?stack_id={stack_id}")
    assert targets["migratable"]["ok"], targets["migratable"]
    eligible = {t["node_id"]: t for t in targets["targets"]}
    assert eligible[g.id]["eligible"], eligible[g.id]
    mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
    m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
    taken = row(m, "ports.taken")
    assert taken["level"] == "red", taken
    assert any(int(i.get("port", 0)) == PORT for i in taken["params"]["items"]), taken["params"]
    try:
        ctx.api.call("POST", f"/migrations/{mid}/precopy")
    except ApiError as err:
        assert err.status == 409 and json.loads(err.body)["code"] == "checks_failed", err
    else:
        raise E2EError("the pre-copy started with a port taken")
    assert started_at(f.engine, KEY) == before, "the stack was touched by the checks"
    assert get(ctx, mid)["state"] == "ready"
    log(f"M3: port {PORT} held on node G -> red ports.taken, pre-copy refused, stack untouched")
    g.engine.exec("pkill", "-f", f"nc -l -p {PORT}")
    m = check_again(ctx, mid, "ready")
    assert "ports.taken" not in rows(m) and rows(m).get("ports.free") == "green", rows(m)
    return mid


def check_precopy(ctx: Ctx, f: Node, mid: str) -> dict[str, Any]:
    m = accept_yellow(ctx, mid)
    ids = rows(m)
    assert ids.get("copy_source.database_none") == "yellow", ids
    images = row(m, "images.copy")
    refs = [i["reference"] if isinstance(i, dict) else i for i in images["params"]["items"]]
    assert any(LOCAL_IMAGE.split(":")[0] in str(r) for r in refs), images["params"]
    assert ids.get("macvlan.same") == "green" and ids.get("networks.create") == "green", ids
    assert ids.get("macvlan.addresses_kept") == "green", ids
    before = started_at(f.engine, KEY)
    ctx.api.call("POST", f"/migrations/{mid}/precopy", expect=202)
    m = wait_state(ctx, mid, ("precopied",), 900, stop=("failed", "cancelled", "ready"))
    assert m["precopy"] and m["precopy"]["hot"] is False, m["precopy"]
    types = [c["type"] for c in m["children"]]
    assert "backup" in types and "migration.copy" not in types, types
    assert {"image.export", "image.import"} <= set(types), types
    wait_for("the stack running again on node F", lambda: healthy(f.engine, KEY), 120, every=1)
    restarted = started_at(f.engine, KEY)
    assert all(restarted[n] != before[n] for n in before), "the cold copy did not stop the stack"
    log(f"M1: pre-copy done with a cold stage 6 backup (stack stopped once), children {types}")
    return m


def check_m4(
    ctx: Ctx, f: Node, g: Node, mid: str, name: str, portainer: Portainer, env_g: int
) -> None:
    """M4: the arrival's health check fails (no marker file on node G): the switch rolls back
    by itself and the stack runs on node F again."""
    policy_before = policies(f.engine)
    assert set(policy_before.values()) == {"always"}, policy_before
    accept_yellow(ctx, mid)
    switch(ctx, mid, name)
    m = wait_state(ctx, mid, ("rolled_back",), 900, stop=(*SETTLED, "precopied"))
    assert m["failure_reason"] == "not_healthy", brief(m)
    types = [c["type"] for c in m["children"]]
    assert "network.address_probe" in types, types
    wait_for("the stack healthy on node F again", lambda: healthy(f.engine, KEY), 180, every=1)
    assert policies(f.engine) == policy_before, policies(f.engine)
    assert not container_ids(g.engine), container_ids(g.engine)
    assert volume_exists(g.engine, MAPP_VOLUME), "the filled volume on node G was removed"
    assert not portainer_stacks(portainer, env_g), "the Portainer stack on node G was left"
    alert = wait_for("the migration_rolled_back alert", lambda: rolled_back_alert(ctx, mid), 60)
    assert detail(ctx.api, ctx.stacks[KEY])["node_id"] == f.id
    log(
        f"M4: unhealthy on node G -> rolled back ({m['failure_reason']}), stack healthy on node F"
        f" with policies {sorted(set(policy_before.values()))}, volume kept on G, alert "
        f"{alert['event']}"
    )


def check_switch(
    ctx: Ctx, f: Node, g: Node, mid: str, name: str, portainer: Portainer, env_g: int
) -> dict[str, Any]:
    """The switch, once node G has the marker file too: the stack runs on node G."""
    g.engine.exec("sh", "-c", f"mkdir -p {MARKER_DIR} && touch {MARKER_DIR}/ok")
    check_again(ctx, mid, "rolled_back")
    accept_yellow(ctx, mid)
    switch(ctx, mid, name)
    m = wait_state(ctx, mid, ("pending_confirmation",), 900, stop=SETTLED)
    assert m["route"] == "portainer", (m["route"], m["route_reason"])
    assert m["switched_at"] and m["downtime_ms"], (m["switched_at"], m["downtime_ms"])
    st = detail(ctx.api, ctx.stacks[KEY])
    assert st["node_id"] == g.id and st["key"] == KEY, (st["node_id"], st["key"])
    created = portainer_stacks(portainer, env_g)
    assert len(created) == 1 and st["portainer_stack_id"] == created[0]["Id"], (st, created)
    wait_for("the stack healthy on node G", lambda: healthy(g.engine, KEY), 120, every=1)
    assert not any(s["Running"] for s in stack_containers(f.engine, KEY).values())
    assert set(policies(f.engine).values()) <= {"no", ""}, policies(f.engine)
    image = g.engine.docker("image", "inspect", "-f", "{{.Id}}", LOCAL_IMAGE).stdout.strip()
    made = f.engine.docker("image", "inspect", "-f", "{{.Id}}", LOCAL_IMAGE).stdout.strip()
    assert image == made, (image, made)
    reminder = m["addresses"] or {}
    assert {"port": PORT, "protocol": "tcp"} in reminder.get("ports", []), reminder
    assert {"network": MACVLAN, "ip": FIXED_IP} in reminder.get("macvlan", []), reminder
    log(
        f"switch: stack on node G through Portainer, healthy, downtime {m['downtime_ms']} ms; "
        f"M6: local image {LOCAL_IMAGE} loaded on node G (same id) and running"
    )
    return m


def check_m1_data(ctx: Ctx, f: Node, g: Node, vol: Tree, www: Tree) -> None:
    """M1: the trees on node G equal the stopped ones on node F, which hold the files written
    after the pre-copy; no hot copy in the repository."""
    assert_same("the volume on node G", volume_tree(g.engine, MAPP_VOLUME), vol)
    assert_same("the bind folder on node G", folder_tree(g.engine, MAPP_WWW), www)
    assert "after-precopy.txt" in vol.sums and "late.txt" in www.sums, "no late files"
    repo = repository_of(ctx, KEY)
    snaps = json.loads(restic(ctx, repo, "restic --no-lock --no-cache snapshots --json"))
    assert snaps, "no snapshot in the repository"
    hot = [s["short_id"] for s in snaps if "fw-copy=precopy" in (s.get("tags") or [])]
    assert not hot, f"hot copies in the repository: {hot}"
    log(
        f"M1: {len(vol.sums) + len(www.sums)} files on node G identical to node F at the stop "
        f"(late writes included), {len(snaps)} snapshots, none hot"
    )


def check_m5(ctx: Ctx, f: Node) -> None:
    """M5: node F's engine restarted (daemon and agent): the old stack stays off."""
    ids = container_ids(f.engine)
    sh("docker", "restart", "-t", "20", f.engine.name)
    restarted = time.time()
    wait_for(
        "node F's engine to answer",
        lambda: f.engine.docker("version", check=False).returncode == 0,
        90,
        every=1,
    )

    def connected() -> bool:
        node = next(n for n in ctx.api.call("GET", "/nodes") if n["id"] == f.id)
        return bool(node["connected"])

    wait_for("node F's agent connected again", connected, 120, every=1)
    wait_for(
        "the control container (policy always) started by the daemon",
        lambda: stack_running(f.engine, CONTROL),
        60,
        every=1,
    )
    # An observation window: the agent's start-up sweep and recovery run right after it
    # connects; a start of the old containers would come within it.
    time.sleep(20)
    assert container_ids(f.engine) == ids, (container_ids(f.engine), ids)
    states = stack_containers(f.engine, KEY)
    assert states and not any(s["Running"] for s in states.values()), states
    assert set(policies(f.engine).values()) <= {"no", ""}, policies(f.engine)
    started = f.engine.docker(
        "events", "--since", f"{restarted:.0f}", "--until", f"{time.time():.0f}",
        "--filter", "type=container", "--filter", f"label=com.docker.compose.project={MAPP}",
        "--filter", "event=start", "--format", "{{.Actor.Attributes.name}}",
    ).stdout.split()  # fmt: skip
    assert not started, f"old containers started after the restart: {started}"
    log("M5: node F restarted -> old containers stopped (policy no, no start event); control up")


def stack_running(engine: Engine, name: str) -> bool:
    out = engine.docker("inspect", "-f", "{{.State.Running}}", name, check=False)
    return out.stdout.strip() == "true"


def check_m7(ctx: Ctx, g: Node, schedule_id: str, repo: str, before: list[str]) -> None:
    """M7: the round made before the migration backs the stack up on node G, into the same
    repository; the copies made on node F are still there."""
    at = round_time(20)
    ctx.api.call("PATCH", f"/schedules/{schedule_id}", {"time": at, "enabled": True})
    log(f"M7: round enabled at {at} UTC")

    def done() -> dict[str, Any] | None:
        found = ctx.api.call("GET", f"/schedules/{schedule_id}/runs")
        return found[0] if found and found[0]["status"] in RUN_FINAL else None

    run = wait_for("the round's run", done, 240, every=2)
    ctx.api.call("PATCH", f"/schedules/{schedule_id}", {"enabled": False})
    assert run["status"] == "succeeded", run
    ops = ctx.api.call("GET", f"/operations?stack_id={ctx.stacks[KEY]}&type=backup&limit=20")
    sched = [o for o in ops["items"] if o["copy_kind"] == "scheduled"]
    assert sched and sched[0]["node_id"] == g.id and sched[0]["state"] == "succeeded", sched[:1]
    assert repository_of(ctx, KEY) == repo, "a new repository after the migration"
    copies = ctx.api.call("GET", f"/stacks/{ctx.stacks[KEY]}/copies")
    assert {c["repository_id"] for c in copies} == {repo}, copies
    ids = {c["id"] for c in copies}
    assert set(before) <= ids, (before, ids)
    assert any(c["operation_id"] == sched[0]["id"] for c in copies), "no copy of the round"
    log(f"M7: round ran on node G, same repository, {len(copies)} copies kept (history)")


def check_m8_before(
    ctx: Ctx, f: Node, mid: str, ids: dict[str, str], vol: Tree, portainer: Portainer, env_f: int
) -> None:
    """M8: nothing deleted on node F before the confirmation."""
    assert container_ids(f.engine) == ids, (container_ids(f.engine), ids)
    assert_same("the old volume on node F", volume_tree(f.engine, MAPP_VOLUME), vol)
    assert f.engine.docker("network", "inspect", MACVLAN, check=False).returncode == 0
    assert len(portainer_stacks(portainer, env_f)) == 1, "the old Portainer stack is gone"
    assert not removals_on(ctx, ctx.stacks[KEY], f.id), "stack.remove sent to node F"
    m = get(ctx, mid)
    assert m["confirmed_at"] is None and m["state"] == "pending_confirmation", brief(m)
    left = m["left"] or {}
    assert left.get("node_id") == f.id and sorted(left.get("containers") or []), left
    log("M8: before the confirmation, containers, volume, network and Portainer stack intact")


def check_confirm(
    ctx: Ctx, f: Node, g: Node, mid: str, name: str, portainer: Portainer, env_f: int
) -> None:
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/confirm", {"name": name}, headers, expect=202)
    m = wait_state(ctx, mid, ("closed",), 600, stop=("failed",))
    assert m["confirmed_at"], brief(m)
    confirmed = datetime.fromisoformat(m["confirmed_at"])
    removals = removals_on(ctx, ctx.stacks[KEY], f.id)
    assert removals and all(
        datetime.fromisoformat(op["created_at"]) >= confirmed for op in removals
    ), (removals, confirmed)
    assert not container_ids(f.engine), container_ids(f.engine)
    assert not volume_exists(f.engine, MAPP_VOLUME), "the old volume is still on node F"
    assert not portainer_stacks(portainer, env_f), "the old Portainer stack is still there"
    kept = f.engine.exec("sh", "-c", f"test -d {MAPP_WWW} && echo kept").stdout.strip()
    assert kept == "kept", "the bind folder on node F was removed"
    assert healthy(g.engine, KEY), stack_containers(g.engine, KEY)
    log("M8: after the confirmation the old containers, volume and Portainer stack are gone")


def check_agent_route(ctx: Ctx, f: Node, g: Node) -> None:
    """A Compose stack Portainer cannot express (``env_file``): the checks ask node G what the
    recreate would refuse (``restore.stack.check``) and it finds nothing. Checks only."""
    key = f"compose:{AAPP}"
    install_compose(f.engine, ctx.stack.project)
    f.engine.write_file(f"{AAPP_DIR}/compose.yaml", AAPP_COMPOSE)
    f.engine.write_file(f"{AAPP_DIR}/app.env", "GREETING=hello\n")
    f.engine.exec("sh", "-c", f"cd {AAPP_DIR} && /usr/local/bin/docker-compose up -d --wait")
    found = wait_for(
        f"{AAPP} in node F's inventory",
        lambda: (stacks := run_inventory(ctx.api, f.id)).get(key) and stacks,
        90,
        every=3,
    )
    stack_id = str(found[key]["id"])
    prepare_stack(ctx, key, stack_id, ctx.destination)
    wait_read_done(ctx.api, stack_id)
    done = wait_final(ctx, back_up(ctx, key))
    assert done["state"] == "succeeded", done
    body = {"stack_id": stack_id, "target_node_id": g.id}
    mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
    m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
    ids = rows(m)
    assert ids.get("recreate.agent_route") == "yellow", ids
    assert not [i for i, lvl in ids.items() if i.startswith("recreate.") and lvl == "red"], ids
    checks = [c for c in m["children"] if c["type"] == "restore.stack.check"]
    assert [(c["node_id"], c["state"]) for c in checks] == [(g.id, "succeeded")], brief(m)
    ctx.api.call("POST", f"/migrations/{mid}/cancel")
    assert get(ctx, mid)["state"] == "cancelled"
    assert key not in run_inventory(ctx.api, g.id), "the checks created something on node G"
    log("agent route: restore.stack.check ran on node G during the checks, nothing refused")


def test_migration(ctx: Ctx, work: Path) -> None:
    t0 = time.monotonic()
    f, g, portainer, env_f, env_g = start_nodes(ctx, work)
    stack_id = deploy(ctx, f, portainer, env_f)
    name = detail(ctx.api, stack_id)["name"]
    schedule = ctx.api.call(
        "POST",
        "/schedules",
        {
            "name": "fw-e2e-round-migration",
            "time": "03:00",
            "weekdays": ALL_DAYS,
            "time_zone": "UTC",
            "enabled": False,
            "stack_ids": [stack_id],
        },
    )
    mid = check_m3(ctx, f, g, stack_id)
    check_precopy(ctx, f, mid)
    # Written after the pre-copy: only the final copy can bring them.
    in_volume(f.engine, MAPP_VOLUME, "echo late > /v/after-precopy.txt")
    f.engine.write_file(f"{MAPP_WWW}/late.txt", "written after the pre-copy\n")
    sampler = AddressSampler({"F": f.engine, "G": g.engine})
    try:
        check_m4(ctx, f, g, mid, name, portainer, env_g)
        m = check_switch(ctx, f, g, mid, name, portainer, env_g)
    finally:
        sampler.stop()
    assert not sampler.both, f"{FIXED_IP} on both nodes: {sampler.both[:3]}"
    assert sampler.seen["F"] and sampler.seen["G"], sampler.seen
    probes = [c for c in m["children"] if c["type"] == "network.address_probe"]
    assert len(probes) == 2 and all(c["node_id"] == g.id for c in probes), probes
    log(
        f"M2: {FIXED_IP} sampled {sampler.samples} times on both engines across both switches, "
        f"never on two; {len(probes)} address probes on node G, one before each create"
    )
    # Node F's stack is stopped and intact: its trees are the state at the stop.
    ids = container_ids(f.engine)
    vol = volume_tree(f.engine, MAPP_VOLUME)
    www = folder_tree(f.engine, MAPP_WWW)
    check_m1_data(ctx, f, g, vol, www)
    repo = repository_of(ctx, KEY)
    before = [c["id"] for c in ctx.api.call("GET", f"/stacks/{stack_id}/copies")]
    check_m8_before(ctx, f, mid, ids, vol, portainer, env_f)
    check_m5(ctx, f)
    check_m7(ctx, g, str(schedule["id"]), repo, before)
    check_m8_before(ctx, f, mid, ids, vol, portainer, env_f)
    check_confirm(ctx, f, g, mid, name, portainer, env_f)
    check_agent_route(ctx, f, g)
    # The snapshots of the exports and copies are the migration's, whenever an orphan scan (every
    # 10 minutes) met them.
    unknown = [
        a
        for a in ctx.api.call("GET", "/alerts?limit=100")["items"]
        if a["event"] == "unknown_copy" and a["stack_id"] == stack_id
    ]
    assert not unknown, [a["params"] for a in unknown]
    log(f"migration checks took {time.monotonic() - t0:.0f}s")
