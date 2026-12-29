"""Automatic agent updates (phase 3), end to end (./dev e2e-agent-update): a central of version
9.1.0 with two real agents of 9.0.0, each on its own Docker engine.

- AU1: the image of the settings starts but is no agent: after three minutes the old agent of the
  first node is back and connected, with an alert, and the other node is not touched;
- AU2: with the right image both go to 9.1.0 by themselves, one after the other, the alerts close;
  nothing is left of the old containers and of the updaters, the agents keep their identity and
  options, and both still work.
"""

import os
import tempfile
from pathlib import Path
from typing import Any

import fwe2e
from backup import STEP_UP, Ctx, Node, enrol, start_engines, wait_nodes_connected
from fwe2e import log, wait_for
from stage4 import run_inventory

OLD, NEW = "9.0.0", "9.1.0"


def settings(ctx: Ctx, **values: Any) -> None:
    ctx.api.call("PATCH", "/settings/nodes", values, {STEP_UP: ctx.totp.next_code()})


def shown(ctx: Ctx, node: Node) -> dict[str, Any]:
    found: dict[str, Any] = next(n for n in ctx.api.call("GET", "/nodes") if n["id"] == node.id)
    return found


def alerted(ctx: Ctx) -> int:
    found = ctx.api.call("GET", "/alerts?state=open&limit=200")
    return sum(a["event"] == "agent_outdated" for a in found["items"])


def ferryway(node: Node) -> dict[str, str]:
    """Name and state of every Ferryway container of the node."""
    out = node.engine.docker(
        "ps", "-a", "--filter", "label=io.ferryway.component", "--format", "{{.Names}} {{.State}}"
    ).stdout
    return dict(line.split(" ", 1) for line in out.splitlines())


def options(node: Node) -> str:
    fields = ("ReadonlyRootfs", "CapDrop", "SecurityOpt", "RestartPolicy", "NetworkMode", "Binds")
    template = "".join("{{json .HostConfig." + f + "}}" for f in fields)
    return str(node.engine.docker("inspect", "-f", template, node.agent).stdout)


def test_agent_update(ctx: Ctx, agent: str) -> None:
    c_engine, d_engine = start_engines(ctx.stack)
    images = [f"{agent}:{tag}" for tag in (OLD, NEW, "broken")]
    for engine in (c_engine, d_engine):
        engine.load(*images)
    settings(ctx, agent_image=images[0], agent_auto_update=False)
    fwe2e.DEFAULT_AGENT_IMAGE = os.environ["FW_AGENT_IMAGE"] = images[0]
    with tempfile.TemporaryDirectory() as work:
        c = enrol(ctx, c_engine, "node-example-c", "agent-c", Path(work))
        d = enrol(ctx, d_engine, "node-example-d", "agent-d", Path(work))
    before = {n.id: options(n) for n in (c, d)}
    first = {n.id: ferryway(n) for n in (c, d)}
    assert shown(ctx, c)["agent_version"] == OLD
    assert shown(ctx, c)["agent_update"]["state"] == "waiting", shown(ctx, c)

    settings(ctx, agent_image=images[2], agent_auto_update=True)
    wait_for(
        "the first node updating",
        lambda: (shown(ctx, c)["agent_update"] or {}).get("state") == "updating",
        60,
    )
    failed = wait_for(
        "the way back",
        lambda: (u := shown(ctx, c)["agent_update"]) and u["state"] == "failed" and u,
        300,
        every=2,
    )
    assert failed["reason"] == "not_connected", failed
    wait_nodes_connected(ctx, [c, d])
    assert shown(ctx, c)["agent_version"] == OLD
    wait_for("no updater left", lambda: ferryway(c) == first[c.id], 60)
    assert options(c) == before[c.id]
    wait_for("the alert", lambda: alerted(ctx) >= 1, 60)
    assert shown(ctx, d)["agent_update"]["state"] == "waiting" and ferryway(d) == first[d.id]
    log("AU1: an image that never connects: the old agent is back, the other node is untouched")

    settings(ctx, agent_image=images[1])
    for node in (c, d):  # by itself: the failure was of the other image
        wait_for(
            f"{node.name} on {NEW}",
            lambda n=node: shown(ctx, n)["agent_version"] == NEW and shown(ctx, n)["connected"],
            180,
            every=1,
        )
    wait_nodes_connected(ctx, [c, d])
    for node in (c, d):
        wait_for("one agent left", lambda n=node: ferryway(n) == first[n.id], 60)
        assert options(node) == before[node.id], (options(node), before[node.id])
        assert shown(ctx, node)["agent_update"] is None
        env = node.engine.docker("inspect", "-f", "{{json .Config.Env}}", node.agent).stdout
        assert "ENROLL_TOKEN" not in env
        run_inventory(ctx.api, node.id)
    wait_for("the alerts closed", lambda: alerted(ctx) == 0, 60)
    log(f"AU2: both agents on {NEW}, one after the other, same options, nothing left behind")
