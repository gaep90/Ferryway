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
  through the repository, loaded on node G, and the stack starts there. It is larger than the
  64 MB of the service container's /tmp, and after the pre-copy the checks do not call it
  "another image".
- M5: node F's engine restarted after the switch (the daemon, so the agent too): the old
  containers stay stopped with policy "no", with no start event since the restart, while a
  control container with policy ``always`` stopped by hand does start again. Old containers
  started by hand while the migration waits for the confirmation are stopped again.
- M7: a round made before the migration runs on node G into the same repository; the copies
  made on node F are still listed. After the confirmation, once the forget it starts has run,
  the round's copy and a pinned copy made on node F are still there (listed, and their
  snapshots in the repository), and the round still has the stack.
- M8: until the confirmation nothing is deleted on node F (same container ids, the volume
  and the bind folder with their files, the network, the Portainer stack; no ``stack.remove``
  sent there); after it the old containers, volume and Portainer stack are gone, the bind
  folder is kept with every file.

Both nodes are environments of one Portainer CE (the server in node G's engine, local
environment; a Portainer Agent in node F's engine, agent environment), as migration requires.
The stack is created through Portainer on node F, so the switch takes the Portainer route.
A second stack, that Portainer cannot express (agent route), without a database, with a
container that runs once and ends, walks the rest: a volume added after the pre-copy, a retry
after a cancelled attempt that had written data, the way back with the data written on the new
node, what was left there removed, and the confirmation (``check_agent_route``). Then it moves
once more, its new node is revoked before the confirmation, and it starts again on the node it
left (``check_lost_node``).
"""

import base64
import binascii
import contextlib
import json
import os
import re
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backup import (
    STEP_UP,
    Ctx,
    Node,
    back_up,
    enrol,
    hashes_of_folder,
    hashes_of_volume,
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
from stage4 import detail, install_compose, read_definition, run_inventory, wait_read_done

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
LOCAL_IMAGE_MB = 80  # more than the 64 MB /tmp of a service container
AAPP = "fw-e2e-aapp"
AKEY = f"compose:{AAPP}"
AAPP_DIR = "/srv/fw-e2e/aapp"
AAPP_FILES = "/srv/fw-e2e/aapp-files"
ANET = "fw-e2e-anet"
# A credential in a network label (invented): copied to the new node, never in an answer.
LABEL_CANARY = "fw-e2e-label-canary-5f3a91c7"


def aapp_compose(extra: bool = False) -> str:
    """Not expressible in Portainer (``env_file``). ``once`` runs, writes a file and ends; ``app``
    appends a line a second, so that a write lost on the way back shows. ``extra``: with a volume
    that the first pre-copy did not know."""
    return f"""# Ferryway end-to-end fixture (invented values): not expressible in Portainer.
name: {AAPP}
services:
  once:
    image: {BUSYBOX_IMAGE}
    command: ["sh", "-c", "echo prepared > /data/once.txt"]
    restart: "no"
    volumes:
      - adata:/data
  app:
    image: {BUSYBOX_IMAGE}
    command: ["sh", "-c", "while sleep 1; do cat /proc/uptime >> /data/ticks.log; done"]
    restart: always
    stop_grace_period: 1s
    env_file: app.env
    depends_on:
      once:
        condition: service_completed_successfully
    networks: [anet]
    volumes:
      - adata:/data
      - {AAPP_FILES}:/files
{"      - aextra:/extra" if extra else ""}
volumes:
  adata:
{"  aextra:" if extra else ""}
networks:
  anet:
    name: {ANET}
    external: true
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
    made = f"echo made > /made.txt && head -c {LOCAL_IMAGE_MB}000000 /dev/urandom > /big.bin"
    e.docker("run", "--name", "fw-e2e-build", BUSYBOX_IMAGE, "sh", "-c", made)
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
    """The records of the stack on one environment."""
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


def find_alert(ctx: Ctx, event: str, stack_id: str) -> dict[str, Any] | None:
    for state in ("open", "closed"):
        for a in ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]:
            if a["event"] == event and a["stack_id"] == stack_id:
                return dict(a)
    return None


def texts_in(value: Any) -> Iterator[str]:
    """Every text of an answer, also as what it decodes to when it is base64."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from texts_in(k)
            yield from texts_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from texts_in(v)
    elif isinstance(value, str):
        yield value
        if len(value) >= 8 and re.fullmatch(r"[A-Za-z0-9+/_-]+={0,2}", value):
            padded = value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4)
            with contextlib.suppress(binascii.Error, ValueError):
                yield base64.b64decode(padded).decode("utf-8", "replace")


def check_no_label_value(ctx: Ctx, mid: str) -> int:
    """No answer about the migration or its operations holds the value of a network label, in
    clear or encoded; returns how many answers were read."""
    m = get(ctx, mid)
    answers = {f"migration {mid}": m}
    for op_id in [c["id"] for c in m["children"]] + [m["operation_id"]]:
        if op_id:
            op = ctx.api.call("GET", f"/operations/{op_id}")
            answers[f"operation {op['type']} {op_id}"] = op
    for where, answer in answers.items():
        assert not any(LABEL_CANARY in t for t in texts_in(answer)), f"label value in {where}"
    return len(answers)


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
    ctx: Ctx, f: Node, g: Node, mid: str, name: str, portainer: Portainer, env_f: int, env_g: int
) -> None:
    """M4: the arrival's health check fails (no marker file on node G): the switch rolls back
    by itself and the stack runs on node F again."""
    policy_before = policies(f.engine)
    assert set(policy_before.values()) == {"always"}, policy_before
    record = portainer_stacks(portainer, env_f)[0]["Id"]
    # The pre-copy loaded the image itself: the checks after it do not warn of a stranger's.
    after = rows(get(ctx, mid))
    assert "images.tag_exists" not in after and "images.copy" not in after, after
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
    assert not portainer_stacks(portainer, env_g), "the Portainer stack stayed on node G"

    def as_before() -> bool:
        found = portainer_stacks(portainer, env_f)
        return [(s["Id"], s["Status"]) for s in found] == [(record, 1)]

    wait_for("the same Portainer stack active on node F's environment", as_before, 60, every=1)
    alert = wait_for(
        "the migration_rolled_back alert",
        lambda: find_alert(ctx, "migration_rolled_back", ctx.stacks[KEY]),
        60,
    )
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
    record = detail(ctx.api, ctx.stacks[KEY])["portainer_stack_id"]
    switch(ctx, mid, name)
    m = wait_state(ctx, mid, ("pending_confirmation",), 900, stop=SETTLED)
    assert m["route"] == "portainer_move", (m["route"], m["route_reason"])
    assert m["switched_at"] and m["downtime_ms"], (m["switched_at"], m["downtime_ms"])
    st = detail(ctx.api, ctx.stacks[KEY])
    assert st["node_id"] == g.id and st["key"] == KEY, (st["node_id"], st["key"])
    moved = [s["Id"] for s in portainer_stacks(portainer, env_g)]
    assert moved == [record] and st["portainer_stack_id"] == record, (moved, record)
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


def check_started_again(ctx: Ctx, f: Node, g: Node, mid: str) -> None:
    """The old stack started by hand on node F while the migration waits for the confirmation:
    Ferryway stops it there again, and the stack on node G is not touched. ``edge`` stays off
    (its fixed address is in use on node G)."""
    before = started_at(g.engine, KEY)
    names = [n for n in container_ids(f.engine) if "edge" not in n]
    assert len(names) == 2, names
    f.engine.docker("start", *names)
    assert all(stack_running(f.engine, n) for n in names), names
    run_inventory(ctx.api, f.id)
    wait_for(
        "the old containers stopped again on node F",
        lambda: not any(s["Running"] for s in stack_containers(f.engine, KEY).values()),
        120,
        every=1,
    )
    assert set(policies(f.engine).values()) <= {"no", ""}, policies(f.engine)
    stack_id = ctx.stacks[KEY]
    alert = wait_for(
        "the alert about the stack running where it left",
        lambda: find_alert(ctx, "stack_running_on_left_node", stack_id),
        60,
    )
    assert alert["node_id"] == f.id, alert
    assert not find_alert(ctx, "stack_running_on_two_nodes", stack_id), "the stop was not done"
    assert started_at(g.engine, KEY) == before, "the stack on node G was touched"
    assert get(ctx, mid)["state"] == "pending_confirmation"
    log(f"started again on node F by hand ({', '.join(names)}) -> stopped again, alert raised")


def stack_running(engine: Engine, name: str) -> bool:
    out = engine.docker("inspect", "-f", "{{.State.Running}}", name, check=False)
    return out.stdout.strip() == "true"


def check_m7(ctx: Ctx, g: Node, schedule_id: str, repo: str, before: list[str]) -> dict[str, Any]:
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
    made = next((c for c in copies if c["operation_id"] == sched[0]["id"]), None)
    assert made, "no copy of the round"
    log(f"M7: round ran on node G, same repository, {len(copies)} copies kept (history)")
    return dict(made)


def pin_final_copy(ctx: Ctx, m: dict[str, Any]) -> dict[str, Any]:
    """The final cold copy, made on node F, pinned: the retention rules alone may forget it for a
    newer copy of the same day, a clean-up never."""
    finals = [c["id"] for c in m["children"] if c["type"] == "migration.copy"]
    copies = ctx.api.call("GET", f"/stacks/{ctx.stacks[KEY]}/copies")
    copy = next(c for c in copies if c["operation_id"] == finals[-1])
    ctx.api.call("POST", f"/copies/{copy['id']}/pin", {"note": "fw-e2e"})
    return dict(copy)


def check_m7_after(
    ctx: Ctx, mid: str, schedule_id: str, repo: str, kept: list[dict[str, Any]]
) -> None:
    """M7 after the clean-up: the forget that a closed migration starts has run (the copies that
    served only the migration are gone), the others are listed and their snapshots are in the
    repository, and the round still backs the stack up."""
    wanted = {c["id"] for c in kept}

    def forgotten() -> list[dict[str, Any]] | None:
        now = ctx.api.call("GET", f"/stacks/{ctx.stacks[KEY]}/copies")
        extra = [c for c in now if c["kind"] == "migration" and c["id"] not in wanted]
        return None if extra else now

    now = wait_for("the forget after the migration", forgotten, 600, every=3)
    assert wanted <= {c["id"] for c in now if c["status"] == "ok"}, (wanted, now)
    assert {c["repository_id"] for c in now} == {repo}, now
    snaps = json.loads(restic(ctx, repo, "restic --no-lock --no-cache snapshots --json"))
    ids = {s["id"] for s in snaps}
    for c in kept:
        assert {c["data_snapshot_id"], c["meta_snapshot_id"]} <= ids, (c["id"], sorted(ids))
    schedule = ctx.api.call("GET", f"/schedules/{schedule_id}")
    items = [i for i in schedule["items"] if i["stack_id"] == ctx.stacks[KEY]]
    assert len(items) == 1 and items[0]["node_name"] == "node-example-g", schedule["items"]
    assert get(ctx, mid)["state"] == "closed"
    log(f"M7: after the clean-up {len(now)} copies listed, {len(kept)} kept ones in {repo}")


def check_m8_before(
    ctx: Ctx,
    f: Node,
    mid: str,
    ids: dict[str, str],
    trees: tuple[Tree, Tree],
    portainer: Portainer,
    env_g: int,
) -> None:
    """M8: nothing deleted on node F before the confirmation. ``trees``: volume and bind folder
    as they were at the stop."""
    assert container_ids(f.engine) == ids, (container_ids(f.engine), ids)
    assert_same("the old volume on node F", volume_tree(f.engine, MAPP_VOLUME), trees[0])
    assert_same("the old bind folder on node F", folder_tree(f.engine, MAPP_WWW), trees[1])
    assert f.engine.docker("network", "inspect", MACVLAN, check=False).returncode == 0
    assert len(portainer_stacks(portainer, env_g)) == 1, "the Portainer stack is gone"
    assert not removals_on(ctx, ctx.stacks[KEY], f.id), "stack.remove sent to node F"
    m = get(ctx, mid)
    assert m["confirmed_at"] is None and m["state"] == "pending_confirmation", brief(m)
    left = m["left"] or {}
    assert left.get("node_id") == f.id and sorted(left.get("containers") or []), left
    log("M8: before the confirmation, containers, data, network and Portainer stack intact")


def check_confirm(
    ctx: Ctx, f: Node, g: Node, mid: str, name: str, portainer: Portainer, env_g: int, www: Tree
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
    # It moved: it is the one that runs on node G.
    assert len(portainer_stacks(portainer, env_g)) == 1, "the Portainer stack was deleted"
    assert_same("the bind folder kept on node F", folder_tree(f.engine, MAPP_WWW), www)
    left = [(k["kind"], k["name"]) for k in (m["left"] or {}).get("kept") or []]
    assert ("bind", MAPP_WWW) in left, f"the kept folder is not listed: {left}"
    assert healthy(g.engine, KEY), stack_containers(g.engine, KEY)
    log("M8: after the confirmation the old containers and volume are gone, the moved stack stays")


def aapp_up(engine: Engine) -> bool:
    """``app`` runs and ``once`` ended well: the whole stack is up."""
    states = stack_containers(engine, AKEY)
    app = [st for n, st in states.items() if "app-app" in n]
    once = [st for n, st in states.items() if "once" in n]
    return (
        len(app) == 1
        and bool(app[0]["Running"])
        and len(once) == 1
        and once[0]["Status"] == "exited"
        and once[0]["ExitCode"] == 0
    )


def aapp_data(engine: Engine) -> dict[str, str]:
    """SHA-256 of the files in the first volume and in the bind folder (the log that grows
    apart)."""
    vol = hashes_of_volume(engine, f"{AAPP}_adata")
    vol.pop("ticks.log", None)
    out = {f"adata/{k}": v for k, v in vol.items()}
    return out | {f"files/{k}": v for k, v in hashes_of_folder(engine, AAPP_FILES).items()}


def ticks(engine: Engine) -> list[str]:
    return in_volume(engine, f"{AAPP}_adata", "cat /v/ticks.log").splitlines()


def aapp_deploy(ctx: Ctx, f: Node) -> str:
    e = f.engine
    install_compose(e, ctx.stack.project)
    ctx.hidden.append(LABEL_CANARY)
    e.docker(
        "network", "create", "--label", f"example.test/token={LABEL_CANARY}",
        "--label", "example.test/owner=fw-e2e", ANET,
    )  # fmt: skip
    e.write_file(f"{AAPP_DIR}/compose.yaml", aapp_compose())
    e.write_file(f"{AAPP_DIR}/app.env", "GREETING=hello\n")
    e.write_file(f"{AAPP_FILES}/first.txt", "written on node F\n")
    e.write_file(f"{AAPP_FILES}/deleted-on-g.txt", "deleted on node G\n")
    e.exec("sh", "-c", f"cd {AAPP_DIR} && /usr/local/bin/docker-compose up -d")
    wait_for(f"{AAPP} up on node F", lambda: aapp_up(e), 60, every=1)
    found = wait_for(
        f"{AAPP} in node F's inventory",
        lambda: (stacks := run_inventory(ctx.api, f.id)).get(AKEY) and stacks,
        90,
        every=3,
    )
    stack_id = str(found[AKEY]["id"])
    prepare_stack(ctx, AKEY, stack_id, ctx.destination)
    settings = {"max_downtime_minutes": 10, "health_timeout_minutes": 1}
    ctx.api.call("PUT", f"/stacks/{stack_id}/backup-settings", settings)
    out = ctx.api.call("PATCH", f"/stacks/{stack_id}", {"has_database": False})
    assert out["has_database"] is False, out
    wait_read_done(ctx.api, stack_id)
    done = wait_final(ctx, back_up(ctx, AKEY))
    assert done["state"] == "succeeded", done
    return stack_id


def precopy(ctx: Ctx, mid: str) -> dict[str, Any]:
    accept_yellow(ctx, mid)
    ctx.api.call("POST", f"/migrations/{mid}/precopy", expect=202)
    return wait_state(ctx, mid, ("precopied",), 600, stop=("failed", "cancelled", "ready"))


def switch_aapp(ctx: Ctx, g: Node, mid: str) -> dict[str, Any]:
    accept_yellow(ctx, mid)
    switch(ctx, mid, AAPP)
    m = wait_state(ctx, mid, ("pending_confirmation",), 600, stop=SETTLED)
    assert m["route"] == "agent_compose", (m["route"], m["route_reason"])
    wait_for(f"{AAPP} up on node G", lambda: aapp_up(g.engine), 60, every=1)
    return m


def retry(ctx: Ctx, mid: str) -> dict[str, Any]:
    new = str(ctx.api.call("POST", f"/migrations/{mid}/retry", expect=201)["migration_id"])
    return wait_state(ctx, new, ("ready",), 300, stop=("failed", "cancelled"))


def check_agent_route(ctx: Ctx, f: Node, g: Node) -> None:
    """The way of a Compose stack that Portainer cannot express: see the module's text."""
    stack_id = aapp_deploy(ctx, f)
    # An empty volume of the same name, left on node G by someone: it is used, not refused.
    g.engine.docker("volume", "create", f"{AAPP}_adata")
    body = {"stack_id": stack_id, "target_node_id": g.id}
    mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
    m = wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
    ids = rows(m)
    assert ids.get("recreate.agent_route") == "yellow", ids
    assert ids.get("names.reusable") == "green", ids
    assert not [i for i, lvl in ids.items() if i.startswith("recreate.") and lvl == "red"], ids
    checks = [c for c in m["children"] if c["type"] == "restore.stack.check"]
    assert [(c["node_id"], c["state"]) for c in checks] == [(g.id, "succeeded")], brief(m)
    assert AKEY not in run_inventory(ctx.api, g.id), "the checks created something on node G"
    log("agent route: restore.stack.check ran on node G during the checks, nothing refused")

    # The pre-copy fills the reused volume: the checks after it know it as this migration's.
    m = precopy(ctx, mid)
    red = [i for i, lvl in rows(m).items() if lvl == "red"]
    assert not red, (red, [c for c in m["checks"] if c["level"] == "red"])
    label = '{{index .Labels "example.test/token"}}'
    copied = g.engine.docker("network", "inspect", "-f", label, ANET).stdout.strip()
    assert copied == LABEL_CANARY, "the network on node G has not the labels of node F's"
    read = check_no_label_value(ctx, mid)
    log(f"a network label's value reached node G and none of {read} answers, encoded or not")

    # A volume added after the pre-copy is copied too, once the pre-copy is made again.
    f.engine.write_file(f"{AAPP_DIR}/compose.yaml", aapp_compose(extra=True))
    f.engine.exec("sh", "-c", f"cd {AAPP_DIR} && /usr/local/bin/docker-compose up -d")
    wait_for(f"{AAPP} up again on node F", lambda: aapp_up(f.engine), 60, every=1)
    in_volume(f.engine, f"{AAPP}_aextra", "echo 'added later' > /v/later.txt")
    run_inventory(ctx.api, f.id)
    read_definition(ctx.api, stack_id)
    check_again(ctx, mid, "precopied")
    m = precopy(ctx, mid)
    assert f"{AAPP}_aextra" in m["prepared"]["volumes"], m["prepared"]
    log("a volume added after the pre-copy is in the next one")

    # A cancelled attempt that had written data, then "Try again".
    ctx.api.call("POST", f"/migrations/{mid}/cancel")
    assert get(ctx, mid)["state"] == "cancelled"
    m = retry(ctx, mid)
    ids = rows(m)
    assert ids.get("names.earlier_attempt") == "yellow", ids
    assert ids.get("binds.earlier_attempt") == "yellow", ids
    mid = str(m["id"])
    precopy(ctx, mid)
    log("try again after a cancelled attempt that had filled volumes and folder: pre-copy done")
    f.engine.write_file(f"{AAPP_FILES}/late.txt", "written after the pre-copy\n")
    switch_aapp(ctx, g, mid)
    data = aapp_data(g.engine)
    assert data == aapp_data(f.engine) and "files/late.txt" in data, data
    assert "later.txt" in hashes_of_volume(g.engine, f"{AAPP}_aextra")

    # Back to node F with what was written on node G, down to its last line.
    in_volume(g.engine, f"{AAPP}_adata", "echo 'from node G' > /v/written-on-g.txt")
    g.engine.write_file(f"{AAPP_FILES}/written-on-g.txt", "from node G\n")
    g.engine.exec("rm", f"{AAPP_FILES}/deleted-on-g.txt")
    back = {"name": AAPP, "copy_first": True}
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/return", back, headers, expect=202)
    m = wait_state(ctx, mid, ("returned",), 900, stop=("pending_confirmation", "rollback_failed"))
    assert not m["failure_reason"], brief(m)
    wait_for(f"{AAPP} up on node F again", lambda: aapp_up(f.engine), 60, every=1)
    assert not any(s["Running"] for s in stack_containers(g.engine, AKEY).values())
    data, stayed = aapp_data(f.engine), aapp_data(g.engine)
    assert data == stayed, (sorted(data), sorted(stayed))
    assert "adata/written-on-g.txt" in data and "files/written-on-g.txt" in data, sorted(data)
    assert "files/deleted-on-g.txt" not in data, sorted(data)
    last = ticks(g.engine)
    assert last and ticks(f.engine)[: len(last)] == last, "lines written on node G are missing"
    assert detail(ctx.api, stack_id)["node_id"] == f.id
    log(f"back to node F with the {len(last)} lines and the files written on node G")

    # What was left on node G is removed, folders apart; then a last time, to the confirmation.
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/remove-prepared", {"name": AAPP}, headers, expect=202)
    wait_for(
        "node G without the containers and volumes left there",
        lambda: (
            not stack_containers(g.engine, AKEY) and not volume_exists(g.engine, f"{AAPP}_adata")
        ),
        180,
        every=2,
    )
    assert aapp_up(f.engine), "the removal on node G touched node F"
    wait_state(ctx, mid, ("returned",), 60)
    mid = str(retry(ctx, mid)["id"])
    precopy(ctx, mid)
    switch_aapp(ctx, g, mid)
    # ``once`` has ended on node G too: that is no reason to refuse the confirmation.
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/confirm", {"name": AAPP}, headers, expect=202)
    wait_state(ctx, mid, ("closed",), 600, stop=("failed",))
    assert not stack_containers(f.engine, AKEY), "old containers left on node F"
    assert aapp_up(g.engine), stack_containers(g.engine, AKEY)
    log("a stack with a container that runs once is confirmed and cleaned up")


def check_lost_node(ctx: Ctx, f: Node, g: Node) -> None:
    """The arrival node lost while the migration waits for the confirmation: the stack, moved
    from node G to node F, starts again on node G without node F, with the data it had at the
    switch. Node F is lost by being revoked (the other way, a day without contact, is a test of
    the central), and stays so: this comes last."""
    stack_id = ctx.stacks[AKEY]
    # The confirmation before kept the bind folder on node F, as it must: removed by hand.
    f.engine.exec("rm", "-rf", AAPP_FILES)
    body = {"stack_id": stack_id, "target_node_id": f.id}
    mid = str(ctx.api.call("POST", "/migrations", body)["migration_id"])
    wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
    precopy(ctx, mid)
    m = switch_aapp(ctx, f, mid)
    assert not m["can"]["return_lost"], m["can"]
    at_switch = aapp_data(g.engine)
    in_volume(f.engine, f"{AAPP}_adata", "echo 'lost with node F' > /v/written-on-f.txt")
    lost = {"name": AAPP, "copy_first": False, "arrival_lost": True}
    headers = {STEP_UP: ctx.totp.next_code()}
    refused = ctx.api.call("POST", f"/migrations/{mid}/return", lost, headers, expect=409)
    assert "arrival_not_lost" in json.dumps(refused), refused

    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/nodes/{f.id}/revoke", {"name": f.name}, headers)
    can = wait_for(
        "the way out of a lost node",
        lambda: (c := get(ctx, mid)["can"])["return_lost"] and c,
        60,
    )
    assert not can["return"] and not can["confirm"], can
    headers = {STEP_UP: ctx.totp.next_code()}
    ctx.api.call("POST", f"/migrations/{mid}/return", lost, headers, expect=202)
    m = wait_state(ctx, mid, ("returned",), 300, stop=("pending_confirmation",))
    assert m["origin_healthy"] is True, brief(m)
    wait_for(f"{AAPP} up on node G again", lambda: aapp_up(g.engine), 60, every=1)
    data = aapp_data(g.engine)
    assert data == at_switch, (sorted(data), sorted(at_switch))
    assert detail(ctx.api, stack_id)["node_id"] == g.id
    # Nothing of the migration is in the way any more: the stack is backed up on node G.
    done = wait_final(ctx, back_up(ctx, AKEY))
    assert done["state"] == "succeeded" and done["node_id"] == g.id, done
    log("arrival node lost before the confirmation -> the stack runs on the node it left")


def test_migration(ctx: Ctx, work: Path) -> None:
    t0 = time.monotonic()
    f, g, portainer, env_f, env_g = start_nodes(ctx, work)
    import routes  # here: it imports this module

    if os.environ.get("FW_E2E_PART") == "routes":  # development only
        return routes.test_routes(ctx, work, f, g, portainer, env_f, env_g)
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
        check_m4(ctx, f, g, mid, name, portainer, env_f, env_g)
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
    check_m8_before(ctx, f, mid, ids, (vol, www), portainer, env_g)
    check_m5(ctx, f)
    check_started_again(ctx, f, g, mid)
    pinned = pin_final_copy(ctx, m)
    of_round = check_m7(ctx, g, str(schedule["id"]), repo, before)
    check_m8_before(ctx, f, mid, ids, (vol, www), portainer, env_g)
    check_confirm(ctx, f, g, mid, name, portainer, env_g, www)
    check_m7_after(ctx, mid, str(schedule["id"]), repo, [pinned, of_round])
    check_agent_route(ctx, f, g)
    routes.test_routes(ctx, work, f, g, portainer, env_f, env_g)
    check_lost_node(ctx, f, g)
    # The snapshots of the exports and copies are the migration's, whenever an orphan scan (every
    # 10 minutes) met them.
    unknown = [
        a
        for a in ctx.api.call("GET", "/alerts?limit=100")["items"]
        if a["event"] == "unknown_copy" and a["stack_id"] == stack_id
    ]
    assert not unknown, [a["params"] for a in unknown]
    log(f"migration checks took {time.monotonic() - t0:.0f}s")
