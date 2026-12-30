"""Nodes outside the network, end to end (./dev e2e-remote): the agent port behind nginx on 443,
with the configuration given to administrators (deploy/nginx/agents-443.conf).

- RM1: nginx sends the agents' name to Ferryway and still serves another site on the same port,
  which sees its visitors' addresses; the check of the public address tells the two apart;
- RM2: a node that can reach nothing but port 443 enrols, connects and is backed up, within its
  upload limit;
- RM3: the line is cut during the copy: the stack is never left stopped, the node connects again
  and the next backup works.
"""

import json
import ssl
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

from backup import (
    BAPP,
    RESTIC_IMAGE,
    Ctx,
    back_up,
    create_destination,
    deploy,
    node_files,
    prepare_stack,
    stack_containers,
    start_engines,
    started_at,
    wait_copy_running,
    wait_final,
)
from fwe2e import ROOT, Engine, ensure_images, log, sh, wait_for
from stage4 import run_inventory

NGINX_IMAGE = "nginx:1.31.11-alpine"
AGENTS, SITE = "agents.example.test", "site.example.test"
LIMIT_MBIT = 8
KEY = f"compose:{BAPP}"
DATA_MIB = 30


def nginx_conf(target: str) -> str:
    """The administrators' file, with this test's agent port, after a site's own block."""
    text = (ROOT / "deploy/nginx/agents-443.conf").read_text()
    assert text.count("192.0.2.10:8443") == 1
    return (
        "events {}\n"
        "http {\n"
        "  server {\n"
        "    listen 127.0.0.1:8444 ssl proxy_protocol;\n"
        "    set_real_ip_from 127.0.0.1;\n"
        "    real_ip_header proxy_protocol;\n"
        f"    server_name {SITE};\n"
        "    ssl_certificate /etc/nginx/site.pem;\n"
        "    ssl_certificate_key /etc/nginx/site.key;\n"
        '    location / { return 200 "site $remote_addr"; }\n'
        "  }\n"
        "}\n" + text.replace("192.0.2.10:8443", target)
    )


def start_nginx(ctx: Ctx, work: Path) -> str:
    ensure_images(NGINX_IMAGE)
    name = f"{ctx.stack.project}-nginx"
    (work / "nginx.conf").write_text(nginx_conf("agent.example.test:8443"))
    sh(
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", f"/CN={SITE}", "-addext", f"subjectAltName=DNS:{SITE}",
        "-keyout", str(work / "site.key"), "-out", str(work / "site.pem"),
    )  # fmt: skip
    (work / "site.key").chmod(0o644)  # invented, for this test only
    sh(
        "docker", "create", "--name", name, "--label", f"fw-e2e={ctx.stack.project}",
        "--network", ctx.stack.network, "--network-alias", AGENTS, "--network-alias", SITE,
        NGINX_IMAGE,
    )  # fmt: skip
    for file in ("nginx.conf", "site.pem", "site.key"):
        sh("docker", "cp", str(work / file), f"{name}:/etc/nginx/{file}")
    sh("docker", "start", name)
    return name


def visit(work: Path) -> str:
    tls = ssl.create_default_context(cafile=str(work / "site.pem"))
    with urllib.request.urlopen(f"https://{SITE}/", timeout=10, context=tls) as answer:
        return str(answer.read().decode())


def cut(engine: Engine, on: bool) -> None:
    """Drop what the node's containers send to port 443, and what comes back."""
    for port in ("--dport", "--sport"):
        rule = ("FORWARD", "-p", "tcp", port, "443", "-j", "DROP")
        engine.exec("iptables", "-I" if on else "-D", *rule)


def test_remote(ctx: Ctx) -> None:
    ensure_images(RESTIC_IMAGE)
    c, d = start_engines(ctx.stack)
    deploy(ctx.stack, c, d)
    c.docker("exec", f"{BAPP}-db-1", "sh", "-c",
             f"head -c {DATA_MIB}m /dev/urandom > /var/lib/db/big.bin")  # fmt: skip
    # The node reaches nothing but 443: the agent port itself is closed to it.
    c.exec("iptables", "-I", "FORWARD", "-p", "tcp", "--dport", "8443", "-j", "REJECT")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        start_nginx(ctx, work)
        address = "/settings/nodes/public-address"

        def check(host: str) -> str:
            return str(ctx.api.call("PUT", address, {"host": host, "port": 443})["check"])

        site = wait_for("the site behind nginx", lambda: reached(work), 30)
        runner = own_address(ctx)
        assert site == f"site {runner}", (site, runner)
        assert check(SITE) == "other_certificate"
        assert check("nowhere.example.test") == "name_not_found"
        wait_for("Ferryway at the public address", lambda: check(AGENTS) == "ok", 30)
        log("RM1: one port, two services: the site sees its visitors, the agents' name is Ferryway")

        out = ctx.api.call("POST", "/nodes/enrollment", {"name": "far-example", "remote": True})
        assert out["agent_url"] == f"https://{AGENTS}:443", out["agent_url"]
        ctx.secrets.append(out["token"])
        agent = ctx.stack.run_agent(out["command"], "agent-far", c)

        def node() -> dict[str, Any]:
            found = [n for n in ctx.api.call("GET", "/nodes") if n["name"] == "far-example"]
            return found[0] if found else {}

        wait_for("the node connected", lambda: node().get("connected"), 90)
        node_id = node()["id"]
        node_files(c, agent, work / "far")
        run_inventory(ctx.api, node_id)
        stack = next(s for s in ctx.api.call("GET", "/stacks") if s["key"] == KEY)
        prepare_stack(ctx, KEY, stack["id"], create_destination(ctx))
        ctx.api.call("PUT", f"/nodes/{node_id}/upload-limit", {"megabits": LIMIT_MBIT})

        # RM3 on the first copy: long enough to be cut in the middle.
        before = started_at(c, KEY)
        op_id = back_up(ctx, KEY)
        wait_copy_running(ctx, op_id, step="hot")
        time.sleep(8)
        cut(c, True)
        log("RM3: line cut during the copy")
        time.sleep(60)
        assert started_at(c, KEY) == before, "the stack was touched while the line was down"
        cut(c, False)
        op = wait_final(ctx, op_id, 600)
        log(f"RM3: the cut backup ended {op['state']} ({op['detail']})")
        wait_for("the node connected again", lambda: node()["connected"], 120)
        wait_for("the stack running", lambda: running(c), 60)

        c.docker(
            "exec", f"{BAPP}-db-1", "sh", "-c",
            f"head -c {DATA_MIB}m /dev/urandom > /var/lib/db/more.bin",
        )  # fmt: skip
        t0 = time.monotonic()
        op = wait_final(ctx, back_up(ctx, KEY), 600)
        assert op["state"] == "succeeded", json.dumps(op)[:2000]
        hot = next(step["duration_s"] for step in op["steps"] if step["name"] == "hot")
        least = DATA_MIB * 1024 * 1024 * 8 / (LIMIT_MBIT * 1_000_000)
        assert hot > least * 0.8, f"{DATA_MIB} MiB sent in {hot:.0f}s: over the limit"
        log(f"RM2: backed up through 443 in {time.monotonic() - t0:.0f}s, {op['state']}")
        assert running(c)


def running(engine: Engine) -> bool:
    return all(s["Running"] for s in stack_containers(engine, KEY).values())


def reached(work: Path) -> str | None:
    try:
        return visit(work)
    except OSError:
        return None


def own_address(ctx: Ctx) -> str:
    assert ctx.stack.relay is not None
    return ctx.stack.relay.address
