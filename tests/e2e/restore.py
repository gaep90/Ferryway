"""End-to-end checks of the restore (stage 10), part of ``./dev e2e`` (``backup.py``).

Acceptance tests of phase 1 closed here, with real containers only:

- P12, mode 1 (in place): the Compose stack's volume and bind folder are changed (files
  edited, deleted, added, a mode and a link changed), then restored from a copy; afterwards
  every file has the SHA-256, type, mode, owner and modification time it had when the copy
  was made, the added file is gone, the link points where it did, the safety copy exists and
  the stack runs again (healthy).
- Mode 2 (into new volumes, same node): the volume and the bind folder land in new volumes
  with the same files, and the stack is not touched (same container start times).
- P13, mode 3 (whole stack on another node), both ways the specification names:
  - without Portainer: the Compose stack moves to a new node (``node-example-e``, its own
    engine) by the agent's Compose route; it runs healthy there with identical files (named
    volume and bind folder at its path), the old node's containers stay stopped, the stack
    belongs to the new node, a remnant is recorded on the old one, and the next backup runs
    on the new node into the same repository; the old stack started again on the old node, by
    ``docker start``, by a redeploy that creates its containers again and by a power loss of
    the node, is stopped there each time, with the restart policies at "no" and the new node
    untouched;
  - with Portainer: a Portainer CE server is then started in the new node's engine and
    registered, and a second Compose stack (one file, a named volume only, so Portainer can
    express it) moves there by the Portainer route: the stack is created in Portainer, runs
    healthy with identical files, and the Ferryway stack is linked to the Portainer stack.
"""

import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backup import (
    BAPP,
    BAPP_BIND,
    BAPP_DIR,
    BAPP_VOLUME,
    DEFINITION_CANARY,
    FINAL,
    STEP_UP,
    Ctx,
    Node,
    back_up,
    enrol,
    in_volume,
    prepare_stack,
    repository_of,
    running_since,
    stack_containers,
    started_at,
    wait_final,
)
from fwe2e import BUSYBOX_IMAGE, E2EError, Engine, ensure_images, env, log, sh, wait_for
from fwportainer import Portainer
from stage4 import detail, run_inventory, wait_read_done

PAPP = "fw-e2e-papp"
PAPP_DIR = "/srv/fw-e2e/papp"
PAPP_VOLUME = f"{PAPP}_pdata"
PORTAINER_INSTANCE = "portainer-example-e"
# An invented secret in the Portainer fixture's definition (P17): the stack moved through
# Portainer must arrive with it (its containers' environment), and nothing else may show it.
PAPP_CANARY = "e2e-pdef-" + secrets.token_urlsafe(18)


def papp_compose() -> str:
    return f"""# Ferryway end-to-end restore fixture (invented values): one Compose file, a named
# volume only, so a Portainer string stack can express it.
name: {PAPP}
services:
  app:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "86400"]
    stop_grace_period: 1s
    environment:
      APP_TOKEN: {PAPP_CANARY}
    healthcheck:
      test: ["CMD", "true"]
      interval: 2s
      timeout: 2s
      retries: 3
    volumes:
      - pdata:/var/lib/app
volumes:
  pdata:
"""


# --- file trees -------------------------------------------------------------------------------

# Every entry below the root: type, mode, owner, group and modification time (busybox stat,
# no link following), the SHA-256 of each file and the target of each link.
TREE_SCRIPT = (
    "cd \"$1\" && echo '== stat' && find . ! -path . -exec stat -c '%n|%F|%a|%u|%g|%Y' {} + "
    "&& echo '== sums' && find . -type f -exec sha256sum {} + "
    "&& echo '== links' && find . -type l -exec sh -c "
    '\'for l; do echo "$l|$(readlink "$l")"; done\' _ {} +'
)


@dataclass
class Tree:
    stat: dict[str, str]
    sums: dict[str, str]
    links: dict[str, str]

    def diff(self, other: "Tree") -> list[str]:
        out = []
        for name in ("stat", "sums", "links"):
            a, b = getattr(self, name), getattr(other, name)
            for path in sorted(a.keys() | b.keys()):
                if a.get(path) != b.get(path):
                    out.append(f"{name} {path}: {a.get(path)} != {b.get(path)}")
        return out


def parse_tree(text: str) -> Tree:
    sections: dict[str, dict[str, str]] = {"stat": {}, "sums": {}, "links": {}}
    current = ""
    for line in text.splitlines():
        if line.startswith("== "):
            current = line[3:]
            continue
        if current == "sums":
            digest, _, name = line.partition("  ")
            sections["sums"][name.removeprefix("./")] = digest
        elif current in ("stat", "links") and line:
            name, _, rest = line.partition("|")
            sections[current][name.removeprefix("./")] = rest
    if not sections["sums"]:
        raise E2EError("empty file tree")
    return Tree(**sections)


def volume_tree(engine: Engine, volume: str) -> Tree:
    return parse_tree(in_volume(engine, volume, TREE_SCRIPT.replace('"$1"', "/v")))


def folder_tree(engine: Engine, path: str) -> Tree:
    return parse_tree(engine.exec("sh", "-c", TREE_SCRIPT, "sh", path).stdout)


def assert_same(what: str, got: Tree, want: Tree) -> None:
    diff = got.diff(want)
    if diff:
        raise E2EError(f"{what} differs from the copy: {diff[:8]}")


# --- restore plans ----------------------------------------------------------------------------


def get_restore(ctx: Ctx, rid: str) -> dict[str, Any]:
    out: dict[str, Any] = ctx.api.call("GET", f"/restores/{rid}")
    return out


def make_plan(
    ctx: Ctx, key: str, copy_id: str, mode: str, target: str | None = None
) -> dict[str, Any]:
    """A plan with the default items, once its checks are done and none is red."""
    body: dict[str, Any] = {"stack_id": ctx.stacks[key], "copy_id": copy_id, "mode": mode}
    if target:
        body["target_node_id"] = target
    rid = ctx.api.call("POST", "/restores", body)["restore_id"]

    def ready() -> dict[str, Any] | None:
        r = get_restore(ctx, rid)
        return r if r["state"] == "ready" and not r["checks_pending"] else None

    try:
        r = wait_for(f"the checks of the {mode} plan", ready, 300, every=1)
    except E2EError:
        r = get_restore(ctx, rid)
        checks = [(c["id"], c["level"]) for c in r["checks"]]
        raise E2EError(f"plan {r['state']}: {checks}") from None
    red = [(c["id"], c["key"], c["params"]) for c in r["checks"] if c["level"] == "red"]
    assert not red, red
    return r


def run_plan(ctx: Ctx, plan: dict[str, Any], name: str) -> dict[str, Any]:
    """Start with every yellow check accepted (and the typed name and a step-up code, which
    modes 1 and 3 need); returns the restore once its parent operation is final."""
    yellow = [c["id"] for c in plan["checks"] if c["level"] == "yellow"]
    headers = {STEP_UP: ctx.totp.next_code()} if plan["mode"] != "new_volumes" else {}
    body = {"name": name, "accept_warnings": yellow}
    ctx.api.call("POST", f"/restores/{plan['id']}/start", body, headers, expect=202)
    log(f"restore {plan['mode']} started (accepted: {yellow or 'nothing'})")

    def final() -> dict[str, Any] | None:
        r = get_restore(ctx, plan["id"])
        return r if r["run_state"] in FINAL else None

    r = wait_for(f"the {plan['mode']} restore to end", final, 900, every=2)
    if r["run_state"] != "succeeded":
        children = [(ch["type"], ch["state"], ch["failure_reason"]) for ch in r["children"]]
        steps = [(s["name"], s["state"], s["message"]) for s in r["steps"]]
        raise E2EError(
            f"restore {r['mode']} {r['run_state']} ({r['failure_reason']}): {steps} {children}"
        )
    return r


def healthy(engine: Engine, key: str) -> dict[str, dict[str, Any]] | None:
    """The stack's containers when every one runs (healthy when it has a check)."""
    states = stack_containers(engine, key)
    ok = states and all(
        st["Running"] and st.get("Health", {}).get("Status", "healthy") == "healthy"
        for st in states.values()
    )
    return states if ok else None


def copy_of(ctx: Ctx, key: str, op_id: str) -> dict[str, Any]:
    return wait_for(
        "the copy with its metadata snapshot",
        lambda: next(
            (
                cp
                for cp in ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/copies")
                if cp["operation_id"] == op_id and cp["status"] == "ok"
            ),
            None,
        ),
        120,
    )


# --- scenarios --------------------------------------------------------------------------------


def arrived_with(engine: Engine, key: str, canary: str) -> None:
    """Positive control of the P17 definition canaries: the recreated stack's containers carry
    the secret of its definition (the restore moved the real value, not a masked one)."""
    names = list(stack_containers(engine, key))
    found = json.loads(engine.docker("inspect", *names).stdout)
    env = [v for c in found for v in (c.get("Config") or {}).get("Env") or []]
    if f"APP_TOKEN={canary}" not in env:
        raise E2EError(f"the definition secret did not arrive with {key} on {engine.label}")


def check_p12(ctx: Ctx, c: Node, copy: dict[str, Any], vol: Tree, bind: Tree) -> None:
    """P12: mode 1 brings the volume and the bind folder back to the copy."""
    key = f"compose:{BAPP}"
    in_volume(
        c.engine,
        BAPP_VOLUME,
        "echo changed > /v/known.txt && rm /v/sub/blob.bin && echo added > /v/added.txt "
        "&& chmod 0600 /v/known.txt && rm /v/link && ln -s sub /v/link",
    )
    c.engine.exec(
        "sh",
        "-c",
        f"echo changed > {BAPP_BIND}/readme.txt && rm -r {BAPP_BIND}/nested/deeper "
        f"&& echo added > {BAPP_BIND}/added.txt",
    )
    assert volume_tree(c.engine, BAPP_VOLUME).diff(vol), "the volume did not change"
    assert folder_tree(c.engine, BAPP_BIND).diff(bind), "the bind folder did not change"
    before = started_at(c.engine, key)
    plan = make_plan(ctx, key, copy["id"], "in_place")
    r = run_plan(ctx, plan, detail(ctx.api, ctx.stacks[key])["name"])
    assert r["safety_copy_id"] and r["downtime_ms"], (r["safety_copy_id"], r["downtime_ms"])
    safety = next(
        cp for cp in ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/copies")
        if cp["id"] == r["safety_copy_id"]
    )  # fmt: skip
    assert safety["kind"] == "pre_restore" and safety["status"] == "ok", safety
    assert running_since(c.engine, key, before), stack_containers(c.engine, key)
    assert_same("the restored volume", volume_tree(c.engine, BAPP_VOLUME), vol)
    assert_same("the restored bind folder", folder_tree(c.engine, BAPP_BIND), bind)
    log(
        f"P12: in place, {len(vol.sums) + len(bind.sums)} files back to the copy (SHA-256, "
        f"mode, owner, time, links; added files gone), safety copy kept, stack healthy, "
        f"downtime {r['downtime_ms']} ms"
    )


def check_mode2(ctx: Ctx, c: Node, copy: dict[str, Any], vol: Tree, bind: Tree) -> None:
    """Mode 2: into new volumes on the stack's own node; the stack is not touched."""
    key = f"compose:{BAPP}"
    before = started_at(c.engine, key)
    plan = make_plan(ctx, key, copy["id"], "new_volumes", c.id)
    targets = {it["kind"]: it["target"] for it in plan["items"] if it.get("selected", True)}
    assert set(targets) == {"volume", "bind_to_volume"}, plan["items"]
    run_plan(ctx, plan, detail(ctx.api, ctx.stacks[key])["name"])
    assert started_at(c.engine, key) == before, "mode 2 touched the stack"
    assert_same("the new volume", volume_tree(c.engine, targets["volume"]), vol)
    bind_volume = volume_tree(c.engine, targets["bind_to_volume"])
    assert_same("the bind folder's new volume", bind_volume, bind)
    label = '{{index .Labels "io.ferryway.restored-from"}}'
    labels = c.engine.docker("volume", "inspect", "-f", label, targets["volume"]).stdout.strip()
    assert labels == copy["id"], labels
    log(f"mode 2: volume and bind folder restored into new volumes {sorted(targets.values())}")


def new_node(ctx: Ctx, work: Path) -> Node:
    engine = Engine(ctx.stack.project, "bnode3")
    ctx.stack.start_engine(engine)
    engine.load(env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)
    return enrol(ctx, engine, "node-example-e", "agent-e", work)


def check_p13_agent(
    ctx: Ctx, c: Node, e: Node, copy: dict[str, Any], vol: Tree, bind: Tree
) -> None:
    """P13 without Portainer: the Compose stack recreated on node E by the agent."""
    key = f"compose:{BAPP}"
    repo = repository_of(ctx, key)
    plan = make_plan(ctx, key, copy["id"], "full_stack", e.id)
    assert plan["recreate_route"] == "agent_compose", (plan["recreate_route"], plan["route_reason"])
    r = run_plan(ctx, plan, detail(ctx.api, ctx.stacks[key])["name"])
    assert r["switched_at"] and r["origin_action"] == "stopped", r
    stack = detail(ctx.api, ctx.stacks[key])
    assert stack["node_id"] == e.id and stack["key"] == key, (stack["node_id"], stack["key"])
    states = wait_for("the stack healthy on node E", lambda: healthy(e.engine, key), 120, every=1)
    origin = stack_containers(c.engine, key)
    assert sorted(states) == sorted(origin), (sorted(states), sorted(origin))
    assert not any(st["Running"] for st in origin.values()), origin
    for name in origin:
        policy = c.engine.docker(
            "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", name
        ).stdout.strip()
        assert policy in ("no", ""), (name, policy)
    assert_same("the volume on node E", volume_tree(e.engine, BAPP_VOLUME), vol)
    assert_same("the bind folder on node E", folder_tree(e.engine, BAPP_BIND), bind)
    arrived_with(e.engine, key, DEFINITION_CANARY)
    claims = ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/claims")
    assert any(cl["kind"] == "remnant" and cl["node_id"] == c.id for cl in claims["claims"]), claims
    log("P13 (no Portainer): Compose stack recreated on node E, healthy, files identical")

    op = wait_final(ctx, back_up(ctx, key))
    assert op["state"] == "succeeded" and op["node_id"] == e.id, (op["state"], op["node_id"])
    assert repository_of(ctx, key) == repo, "a new repository after the move"
    log("P13: the next backup ran on node E into the same repository")
    check_remnant_stopped_again(ctx, c, e)


def check_remnant_stopped_again(ctx: Ctx, c: Node, e: Node) -> None:
    """The stack never runs on two nodes: started again on the node the restore moved it from,
    it is stopped there every time: after ``docker start``, after a redeploy (new containers,
    their own restart policy) and after a power loss of the node with the redeployed stack
    running (Docker starts it at boot; the inventory of the agent's new connection shows it)."""
    key = f"compose:{BAPP}"
    on_e = started_at(e.engine, key)

    def stops() -> list[dict[str, Any]]:
        query = f"type=stack.stop&stack_id={ctx.stacks[key]}&node_id={c.id}&limit=200"
        items: list[dict[str, Any]] = ctx.api.call("GET", f"/operations?{query}")["items"]
        return items

    def redeploy() -> None:
        before = set(c.engine.docker("ps", "-aq", "--no-trunc").stdout.split())
        up = "/usr/local/bin/docker-compose up -d --force-recreate --quiet-pull --wait"
        c.engine.exec("sh", "-c", f"cd {BAPP_DIR} && {up}")
        assert set(c.engine.docker("ps", "-aq", "--no-trunc").stdout.split()) - before
        # The fixture has no restart policy (backup.py); a real stack has one.
        names = sorted(stack_containers(c.engine, key))
        c.engine.docker("update", "--restart", "unless-stopped", *names)

    for how in ("docker start", "a redeploy", "a redeploy and a power loss"):
        done = len(stops())
        if how == "docker start":
            c.engine.docker("start", *sorted(stack_containers(c.engine, key)))
        else:
            redeploy()
        running = [n for n, st in stack_containers(c.engine, key).items() if st["Running"]]
        assert running, f"nothing runs on node C after {how}"
        if "power loss" in how:
            sh("docker", "kill", c.engine.name)
            sh("docker", "start", c.engine.name)
        else:
            run_inventory(ctx.api, c.id)

        def stopped(done: int = done) -> bool:
            ops = stops()
            return len(ops) > done and all(op["state"] in FINAL for op in ops)

        wait_for(f"the old stack to be stopped again after {how}", stopped, 240, every=1)
        op = stops()[0]
        assert op["state"] == "succeeded", (how, op["state"], op["failure_reason"])
        states = stack_containers(c.engine, key)
        assert not any(st["Running"] for st in states.values()), (how, states)
        fmt = "{{.HostConfig.RestartPolicy.Name}}"
        found = c.engine.docker("inspect", "-f", fmt, *sorted(states)).stdout.split()
        assert set(found) <= {"no"}, (how, found)
        log(f"the old stack runs again on node C ({how}): stopped, {len(running)} containers")
    assert started_at(e.engine, key) == on_e, "node E was touched"
    assert healthy(e.engine, key), stack_containers(e.engine, key)
    events = [
        a["event"]
        for state in ("open", "closed")
        for a in ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]
        if a["stack_id"] == ctx.stacks[key]
    ]
    assert "stack_running_on_left_node" in events, events
    assert "stack_running_on_two_nodes" not in events, events


def register_portainer(ctx: Ctx, e: Node, name: str = PORTAINER_INSTANCE) -> tuple[Portainer, int]:
    """A Portainer CE of its own in a node's engine, registered in the central."""
    portainer = Portainer(e.engine)
    ensure_images(portainer.image)
    portainer.start()
    ctx.hidden += [portainer.api_key, portainer.password]
    endpoint = portainer.add_local_environment("fw-e2e-local")
    portainer.wait_environment_up(endpoint)
    cert = ctx.api.call("POST", "/portainer-instances/certificate", {"url": portainer.url})
    body = {
        "name": name,
        "url": portainer.url,
        "api_key": portainer.api_key,
        "pinned_cert_pem": cert["pem"],
    }
    ctx.api.call("POST", "/portainer-instances", body, {STEP_UP: ctx.totp.next_code()})

    def linked() -> dict[str, Any] | None:
        n = next(n for n in ctx.api.call("GET", "/nodes") if n["id"] == e.id)
        return n if n["portainer_match"] == "matched" else None

    node = wait_for(f"{e.name} linked to its Portainer environment", linked, 90, every=2)
    assert node["portainer_endpoint_id"] == endpoint, node
    log(f"Portainer CE registered, its local environment linked to {e.name}")
    return portainer, endpoint


def check_p13_portainer(ctx: Ctx, c: Node, e: Node) -> None:
    """P13 with Portainer: a second Compose stack recreated on node E through Portainer."""
    key = f"compose:{PAPP}"
    ctx.hidden.append(PAPP_CANARY)  # only the stack's own containers may show it
    c.engine.write_file(f"{PAPP_DIR}/compose.yaml", papp_compose())
    c.engine.exec("sh", "-c", f"cd {PAPP_DIR} && /usr/local/bin/docker-compose up -d --wait")
    in_volume(
        c.engine,
        PAPP_VOLUME,
        "echo 'portainer fixture' > /v/state.txt && mkdir -p /v/d && "
        "head -c 200000 /dev/urandom > /v/d/blob.bin",
    )
    found = run_inventory(ctx.api, c.id)
    assert key in found, sorted(found)
    prepare_stack(ctx, key, found[key]["id"], ctx.destination)
    wait_read_done(ctx.api, ctx.stacks[key])
    vol = volume_tree(c.engine, PAPP_VOLUME)
    op_id = back_up(ctx, key)
    op = wait_final(ctx, op_id)
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
    copy = copy_of(ctx, key, op_id)

    portainer, endpoint = register_portainer(ctx, e)
    plan = make_plan(ctx, key, copy["id"], "full_stack", e.id)
    assert plan["recreate_route"] == "portainer", (plan["recreate_route"], plan["route_reason"])
    r = run_plan(ctx, plan, detail(ctx.api, ctx.stacks[key])["name"])
    assert r["switched_at"], r
    created = [
        s for s in portainer.call("GET", "/api/stacks")
        if s["Name"] == PAPP and s["EndpointId"] == endpoint
    ]  # fmt: skip
    names = [(s["Name"], s["EndpointId"]) for s in portainer.call("GET", "/api/stacks")]
    assert len(created) == 1, names
    stack = detail(ctx.api, ctx.stacks[key])
    assert stack["node_id"] == e.id, stack["node_id"]
    assert stack["portainer_stack_id"] == created[0]["Id"], (stack["portainer_stack_id"], created)
    wait_for("the Portainer stack healthy on node E", lambda: healthy(e.engine, key), 120, every=1)
    assert not any(st["Running"] for st in stack_containers(c.engine, key).values())
    assert_same("the volume on node E (Portainer)", volume_tree(e.engine, PAPP_VOLUME), vol)
    arrived_with(e.engine, key, PAPP_CANARY)
    log("P13 (Portainer): stack created through Portainer on node E, healthy, files identical")


def test_restore(ctx: Ctx, c: Node, work: Path) -> None:
    t0 = time.monotonic()
    key = f"compose:{BAPP}"
    # The copy carries the Compose files (mode 3, agent route) once a definition is read.
    wait_read_done(ctx.api, ctx.stacks[key])
    vol = volume_tree(c.engine, BAPP_VOLUME)
    bind = folder_tree(c.engine, BAPP_BIND)
    op_id = back_up(ctx, key)
    op = wait_final(ctx, op_id)
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    copy = copy_of(ctx, key, op_id)
    log(f"restore source: copy of {BAPP} with {len(vol.sums) + len(bind.sums)} files")
    check_p12(ctx, c, copy, vol, bind)
    check_mode2(ctx, c, copy, vol, bind)
    e = new_node(ctx, work)
    check_p13_agent(ctx, c, e, copy, vol, bind)
    check_p13_portainer(ctx, c, e)
    log(f"restore checks took {time.monotonic() - t0:.0f}s")
