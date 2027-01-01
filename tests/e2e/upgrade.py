"""Upgrade from a published version (./dev e2e-upgrade): an installation of that version, with its
own images, makes a backup; then the central and the agents become this build, on the same volumes.

Checked: nothing recorded is lost (stack, destination, copies, settings), the older agents still
connect and back up, a migration with them is refused with the reason, the updated agents keep
their identity without a new enrolment, a copy of the old version is restored byte by byte, and the
stack moves to the other node."""

import os
import tempfile
from pathlib import Path
from typing import Any

import fwe2e
import migration
from backup import (
    BAPP,
    BAPP_BIND,
    BAPP_VOLUME,
    Ctx,
    Node,
    back_up,
    create_destination,
    deploy,
    enrol,
    prepare_stack,
    repository_of,
    stack_containers,
    start_central,
    start_engines,
    wait_final,
    wait_nodes_connected,
)
from fwe2e import AGENT_HOST, AGENT_NETWORK, AGENT_PORT, ApiError, env, log, sh, wait_for
from restore import (
    assert_same,
    check_mode2,
    check_p12,
    copy_of,
    folder_tree,
    healthy,
    volume_tree,
)
from stage4 import run_inventory, wait_read_done

KEY = f"compose:{BAPP}"


def recorded(ctx: Ctx) -> dict[str, Any]:
    """What the central knows and an upgrade must keep."""
    sid = ctx.stacks[KEY]
    stack = ctx.api.call("GET", f"/stacks/{sid}")
    return {
        "nodes": sorted((n["id"], n["name"], n["status"]) for n in ctx.api.call("GET", "/nodes")),
        "stack": stack["name"],
        "destinations": sorted((d["id"], d["name"]) for d in ctx.api.call("GET", "/destinations")),
        "copies": sorted(
            (c["id"], c["operation_id"], c["status"])
            for c in ctx.api.call("GET", f"/stacks/{sid}/copies")
        ),
        "limits": (stack["max_downtime_minutes"], stack["health_timeout_minutes"]),
        "repository": repository_of(ctx, KEY),
    }


def replace_agent(ctx: Ctx, node: Node, image: str) -> None:
    """The commands of docs/install.md: only the container goes, no enrolment token."""
    e = node.engine
    e.load(image)
    e.docker("rm", "-f", node.agent)
    e.docker(
        "run", "-d", "--name", node.agent, "--restart", "unless-stopped", "--read-only",
        "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
        "--label", "io.ferryway.component=agent", "--label", f"fw-e2e={ctx.stack.project}",
        "--network", AGENT_NETWORK, "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", f"{node.agent}-state:/state",
        "-e", f"FERRYWAY_CENTRAL_URL=https://{AGENT_HOST}:{AGENT_PORT}", image,
    )  # fmt: skip


def versions(ctx: Ctx) -> dict[str, str]:
    return {n["name"]: n["agent_version"] for n in ctx.api.call("GET", "/nodes")}


def schema(ctx: Ctx) -> str:
    """The database revision, read in the central's container."""
    code = (
        "import sqlite3; db = sqlite3.connect('file:/data/ferryway.sqlite?mode=ro', uri=True); "
        "print(db.execute('select version_num from alembic_version').fetchone()[0])"
    )
    return sh("docker", "exec", ctx.stack.container("app"), "python", "-c", code).stdout.strip()


def good_copy(ctx: Ctx) -> dict[str, Any]:
    op = wait_final(ctx, back_up(ctx, KEY))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    return copy_of(ctx, KEY, op["id"])


def start_migration(ctx: Ctx, target: Node) -> str:
    body = {"stack_id": ctx.stacks[KEY], "target_node_id": target.id}
    return str(ctx.api.call("POST", "/migrations", body)["migration_id"])


def test_upgrade(ctx: Ctx, new_central: str, new_agent: str) -> None:
    stack = ctx.stack
    c_engine, d_engine = start_engines(stack)
    deploy(stack, c_engine, d_engine)
    with tempfile.TemporaryDirectory() as work:
        # The command shown by a published central names its own agent image, already loaded.
        fwe2e.DEFAULT_AGENT_IMAGE = env("FW_AGENT_IMAGE")
        c = enrol(ctx, c_engine, "node-example-c", "agent-c", Path(work))
        d = enrol(ctx, d_engine, "node-example-d", "agent-d", Path(work))
    ctx.destination = create_destination(ctx)
    prepare_stack(ctx, KEY, run_inventory(ctx.api, c.id)[KEY]["id"], ctx.destination)
    wait_read_done(ctx.api, ctx.stacks[KEY])
    old_copy = good_copy(ctx)
    vol, bind = volume_tree(c.engine, BAPP_VOLUME), folder_tree(c.engine, BAPP_BIND)
    before, old, revision = recorded(ctx), versions(ctx), schema(ctx)
    old_image = ctx.api.call("GET", "/settings/nodes")["agent_image"]
    log(f"old version: agents {old}, one copy, proposed agent image {old_image}")

    # 1. The central, on the same volumes.
    os.environ["FERRYWAY_CENTRAL_IMAGE"] = new_central
    stack.compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "120")
    start_central(ctx)
    wait_nodes_connected(ctx, [c, d])
    assert recorded(ctx) == before, (recorded(ctx), before)
    # The database is copied before its schema changes, and only then.
    changed = schema(ctx) != revision
    listed = sh("docker", "exec", stack.container("app"), "ls", "/data/backups", check=changed)
    saved = listed.stdout.split()
    assert any(f.endswith(".sqlite") for f in saved) == changed, (revision, saved)
    image = ctx.api.call("GET", "/settings/nodes")["agent_image"]
    assert image != old_image, image
    log(f"central upgraded, all recorded data there, database copy {saved}, agent image {image}")

    # 2. The older agents: backups go on. Those of 0.1.0 cannot migrate, and the refusal says
    # why; later ones can: their check is started and cancelled, the move comes after step 3.
    assert versions(ctx) == old
    good_copy(ctx)
    if all(v.startswith("0.1.") for v in old.values()):
        try:
            start_migration(ctx, d)
        except ApiError as err:
            assert "target_not_eligible" in str(err), err
        else:
            raise AssertionError("a migration started towards an agent that cannot do it")
        log("with older agents: a backup succeeds, a migration is refused")
    else:
        # Cancelling runs the postponed retention, which keeps one copy a day: pin the old one.
        ctx.api.call("POST", f"/copies/{old_copy['id']}/pin", {"note": "fw-e2e"})
        early = start_migration(ctx, d)
        migration.wait_state(ctx, early, ("ready",), 300, stop=("failed", "cancelled"))
        ctx.api.call("POST", f"/migrations/{early}/cancel")
        migration.wait_state(ctx, early, ("cancelled",), 60, stop=("failed",))
        log("with older agents: a backup succeeds, a migration passes its check")

    # 3. The agents, keeping their state volume.
    for node in (c, d):
        replace_agent(ctx, node, new_agent)
    wait_for(
        "both agents on the new version",
        lambda: all(v and v != old[n] for n, v in versions(ctx).items()),
        90,
        every=1,
    )
    wait_nodes_connected(ctx, [c, d])
    assert recorded(ctx)["nodes"] == before["nodes"]
    log(f"agents upgraded without a new enrolment: {versions(ctx)}")

    # 4. The copy of the old version comes back, then the stack moves.
    check_p12(ctx, c, old_copy, vol, bind)
    check_mode2(ctx, c, old_copy, vol, bind)
    good_copy(ctx)
    ctx.api.call("PATCH", f"/stacks/{ctx.stacks[KEY]}", {"has_database": False})
    mid = start_migration(ctx, d)
    migration.wait_state(ctx, mid, ("ready",), 300, stop=("failed", "cancelled"))
    migration.precopy(ctx, mid)
    migration.accept_yellow(ctx, mid)
    migration.switch(ctx, mid, before["stack"])
    migration.wait_state(ctx, mid, ("pending_confirmation",), 600, stop=migration.SETTLED)
    wait_for("the stack healthy on node D", lambda: healthy(d.engine, KEY), 60, every=1)
    assert not any(s["Running"] for s in stack_containers(c.engine, KEY).values())
    assert_same("the moved volume", volume_tree(d.engine, BAPP_VOLUME), vol)
    assert_same("the moved folder", folder_tree(d.engine, BAPP_BIND), bind)
    log("the stack moved to node D with the same data and is stopped on node C")


def old_version() -> tuple[str, str]:
    """Point the run at the images of the old version; returns this build's (central, agent)."""
    new = env("FERRYWAY_CENTRAL_IMAGE"), env("FW_AGENT_IMAGE")
    os.environ["FERRYWAY_CENTRAL_IMAGE"] = env("FW_FROM_CENTRAL")
    os.environ["FW_AGENT_IMAGE"] = env("FW_FROM_AGENT")
    return new
