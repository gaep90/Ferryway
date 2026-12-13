"""End-to-end checks of the recovery (stage 11), part of ``./dev e2e`` (``backup.py``), run last.

Acceptance tests of phase 1 closed here, with real containers only:

- P16: with the central stopped, the offline tool ``ferryway-recover`` (built from
  ``tools/recover`` by ``./dev e2e``; the master key on standard input only) and plain restic
  0.20.0 follow ``docs/recovery.md``: the catalog password, the newest catalog dumped from the
  local destination, the stack's repository found in its ``repositories`` table (and the copy
  in ``backup_copies``), the repository password, one volume restored by its snapshot id into a
  new Docker volume: the same file tree as when the copy was made.
- P15: the central's database deleted (the SQLite file with its ``-wal`` and ``-shm``; the
  master key file stays, as on a central whose disk kept it) and the central started again: it
  is in setup mode with a new setup code; "restore an existing installation" through the API
  with the master key and the local destination (a wrong key refused first, without echoing
  it) leaves setup mode, and the comparison with the destinations reports no difference. The
  same user signs in with the same password and TOTP; every node that was connected reconnects
  on its own (agent containers not restarted, no new enrolment) and a revoked node stays
  refused; a backup to the local destination and one to the SFTP destination (its password
  comes back encrypted in the catalog) succeed, and a second comparison is still clean.
- P17, places the earlier checks do not reach: the definition canary planted in the Compose
  fixture is in the clear view (positive control) and nowhere else: not in the masked views,
  the audit exports (CSV and JSON), the catalog, the database files of the data volume, the
  restic metadata of every repository (tags, hosts, paths); nor are the repository and
  catalog passwords, the node keys, the SFTP password, the Portainer key or the master key.
  ``backup.check_leaks`` then scans every API answer and log of the run.
"""

import base64
import hashlib
import json
import os
import re
import ssl
import subprocess
import time
from pathlib import Path
from typing import Any

from backup import (
    BACKUP_DIR,
    BAPP,
    BAPP_VOLUME,
    BSINGLE,
    DEFINITION_CANARY,
    RESTIC,
    RESTIC_IMAGE,
    ROOT,
    STEP_UP,
    Ctx,
    back_up,
    repository_of,
    wait_final,
)
from fwe2e import (
    BUSYBOX_IMAGE,
    CentralDownError,
    E2EError,
    env,
    log,
    repo_password,
    sh,
    wait_for,
)
from restore import TREE_SCRIPT, Tree, assert_same, copy_of, parse_tree, volume_tree
from stage4 import check_no_leak

DESTINATION = {"kind": "local", "params": {"path": BACKUP_DIR}, "root": ROOT}
CATALOG_REPO = f"{BACKUP_DIR}/{ROOT}/catalog"
DB_FILES = ("ferryway.sqlite", "ferryway.sqlite-wal", "ferryway.sqlite-shm")


# --- the offline tool and plain restic ---------------------------------------------------------


def recover(ctx: Ctx, *args: str, key: str | None = None) -> subprocess.CompletedProcess[str]:
    """``ferryway-recover`` with the master key on standard input (a pipe, never an argument)."""
    return subprocess.run(  # noqa: S603
        [env("FW_RECOVER_BIN"), *args],
        input=(ctx.master_key if key is None else key) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )


def password_from_tool(ctx: Ctx, *args: str) -> str:
    result = recover(ctx, *args)
    if result.returncode != 0:
        raise E2EError(f"ferryway-recover {args[0]} failed ({result.returncode})")
    password = result.stdout.strip()
    assert password and "\n" not in password, "the tool printed more than the password"
    ctx.hidden.append(password)
    return password


def plain_restic(
    ctx: Ctx, password: str, repository: str, script: str, mounts: tuple[str, ...] = ()
) -> bytes:
    """A shell script in a throw-away restic 0.20.0 container on the test host, the local
    destination's folder mounted read-only, the password in the environment only."""
    name = f"{ctx.stack.project}-recover"
    cmd = [
        "docker", "run", "--rm", "--name", name, "--label", f"fw-e2e={ctx.stack.project}",
        "--network", "none", "-e", "RESTIC_PASSWORD", "-e", "RESTIC_REPOSITORY",
        "-v", f"{ctx.stack.project}_backup:{BACKUP_DIR}:ro", *mounts,
        "--tmpfs", "/restore", "--entrypoint", "sh", RESTIC_IMAGE, "-c", script,
    ]  # fmt: skip
    environment = {**os.environ, "RESTIC_PASSWORD": password, "RESTIC_REPOSITORY": repository}
    result = subprocess.run(cmd, env=environment, capture_output=True, check=False)  # noqa: S603
    if result.returncode != 0:
        tail = result.stderr.decode(errors="replace")[-600:].replace(password, "***")
        raise E2EError(f"restic in {name} failed ({result.returncode}): {tail}")
    return result.stdout


def table(catalog: dict[str, Any], name: str) -> list[dict[str, Any]]:
    found = next((t for t in catalog["tables"] if t["name"] == name), None)
    if found is None:
        raise E2EError(f"the catalog has no table {name}")
    columns = [c["name"] for c in found["columns"]]
    return [dict(zip(columns, row, strict=True)) for row in found["rows"]]


def busybox(ctx: Ctx, mount: str, script: str) -> bytes:
    """A shell script in a throw-away busybox container on the test host, one volume mounted."""
    cmd = [
        "docker", "run", "--rm", "--label", f"fw-e2e={ctx.stack.project}",
        "--network", "none", "-v", mount, BUSYBOX_IMAGE, "sh", "-c", script,
    ]  # fmt: skip
    return subprocess.run(cmd, capture_output=True, check=True).stdout  # noqa: S603


def host_volume_tree(ctx: Ctx, volume: str) -> Tree:
    return parse_tree(busybox(ctx, f"{volume}:/v:ro", TREE_SCRIPT.replace('"$1"', "/v")).decode())


def check_p16(
    ctx: Ctx, stack_id: str, copy: dict[str, Any], want: Tree
) -> tuple[dict[str, Any], str]:
    """P16, with the central stopped; returns the dumped catalog and the catalog password."""
    bad = recover(ctx, "repo-password", "--repository", ctx.repos[f"compose:{BAPP}"], key="x" * 52)
    assert bad.returncode == 1 and not bad.stdout, (bad.returncode, bad.stdout)
    catalog_password = password_from_tool(ctx, "catalog-password")
    raw = plain_restic(
        ctx,
        catalog_password,
        CATALOG_REPO,
        f"{RESTIC} dump --tag ferryway-catalog latest /ferryway-catalog.json",
    )
    catalog = json.loads(raw)
    assert catalog["format"] == "ferryway-catalog", catalog.get("format")
    repos = [r for r in table(catalog, "repositories") if str(r["stack_id"]) == stack_id]
    assert len(repos) == 1, repos
    repo_id = str(repos[0]["id"])
    assert repo_id == ctx.repos[f"compose:{BAPP}"], "the catalog names another repository"
    snapshots = {str(c["data_snapshot_id"]) for c in table(catalog, "backup_copies")}
    assert copy["data_snapshot_id"] in snapshots, "the newest copy is not in the catalog"

    password = password_from_tool(ctx, "repo-password", "--repository", repo_id)
    # The same derivation as the central's (P4 checks it against the shared test vectors).
    assert password == repo_password(ctx.master_key, repo_id)
    volume = f"{ctx.stack.project}-recovered"
    sh("docker", "volume", "create", "--label", f"fw-e2e={ctx.stack.project}", volume)
    # restic restores the volume's folder of the copy straight into the new volume: a busybox
    # ``cp -a`` from a scratch folder (docs/recovery.md) would not keep the time of a link.
    plain_restic(
        ctx,
        password,
        f"{BACKUP_DIR}/{ROOT}/repos/{repo_id}",
        f"{RESTIC} snapshots -q >/dev/null && {RESTIC} restore -q --target /dst "
        f"{copy['data_snapshot_id']}:/data/volumes/{BAPP_VOLUME}",
        ("-v", f"{volume}:/dst"),
    )
    assert_same("the volume restored with the offline tool", host_volume_tree(ctx, volume), want)
    log(
        "P16: central stopped; ferryway-recover + plain restic: catalog read, repository found, "
        f"volume restored by snapshot id into a new Docker volume, {len(want.sums)} files identical"
    )
    return catalog, catalog_password


# --- P15 ----------------------------------------------------------------------------------------


def data_volume(ctx: Ctx, script: str, read_only: bool = True) -> bytes:
    """A shell script in a busybox container with the central's data volume at /d."""
    return busybox(ctx, f"{ctx.stack.project}_data:/d" + (":ro" if read_only else ""), script)


def wrong_master_key() -> str:
    text = base64.b32encode(os.urandom(32)).decode().rstrip("=")
    return "-".join(text[i : i + 4] for i in range(0, len(text), 4))


def setup_codes(ctx: Ctx) -> list[str]:
    return re.findall(r"Setup code: (\S+)", ctx.stack.logs(ctx.stack.container("app")))


def ca_fingerprint(pem_file: str) -> str:
    """SHA-256 of the DER form of the CA certificate an agent pinned (lower-case hex)."""
    der = ssl.PEM_cert_to_DER_cert(Path(pem_file).read_text())
    return hashlib.sha256(der).hexdigest()


def agent_started(ctx: Ctx, ids: list[str]) -> dict[str, str]:
    """Start time of the agent container of each node of ``ids`` this part enrolled."""
    return {
        node.name: node.engine.docker(
            "inspect", "-f", "{{.State.StartedAt}}", node.agent
        ).stdout.strip()
        for node in ctx.nodes.values()
        if node.id in ids
    }


def enrolments(ctx: Ctx) -> int:
    return int(ctx.api.call("GET", "/audit?action=node.enroll&outcome=success&limit=1")["total"])


def differences(report: dict[str, Any]) -> list[str]:
    return [
        f"{d['kind']} {d.get('repository_id') or d.get('destination') or ''}"
        for d in report["differences"]
    ]


def check_p15(ctx: Ctx, before: dict[str, Any]) -> None:
    """P15, from a stopped central: database deleted, rebuilt from the key and a destination."""
    present = data_volume(ctx, "ls /d").decode().split()
    assert "ferryway.sqlite" in present and "master.key" in present, present
    data_volume(ctx, "rm -f " + " ".join(f"/d/{f}" for f in DB_FILES), read_only=False)
    present = data_volume(ctx, "ls /d").decode().split()
    assert not set(DB_FILES) & set(present), present
    codes = len(setup_codes(ctx))
    ctx.stack.compose("start", "app", "caddy")
    code = wait_for(
        "a new setup code in the central log",
        lambda: (found := setup_codes(ctx)) and len(found) > codes and found[-1],
        120,
        every=1,
    )

    def setup_mode() -> bool:
        try:
            return bool(ctx.api.call("GET", "/setup/status")["mode"] == "setup")
        except CentralDownError:
            return False

    wait_for("the central in setup mode", setup_mode, 120, every=1)
    assert "local" in ctx.api.call("GET", "/setup/restore/kinds")["kinds"]
    h = {"X-Setup-Code": code}
    wrong = wrong_master_key()
    ctx.hidden.append(wrong)
    refused = ctx.api.call(
        "POST",
        "/setup/restore/inspect",
        {"master_key": wrong, "destination": DESTINATION},
        h,
        expect=(400, 401, 403, 409, 422),
    )
    assert "master_key_wrong" in json.dumps(refused), refused

    body = {"master_key": ctx.master_key, "destination": DESTINATION}
    found = ctx.api.call("POST", "/setup/restore/inspect", body, h)
    assert found["compatible"] is True, found
    counts = found["counts"]
    assert counts.get("nodes", 0) >= len(before["nodes"]), counts
    assert counts.get("stacks", 0) >= len(before["stacks"]), counts
    applied = ctx.api.call(
        "POST", "/setup/restore/apply", {**body, "snapshot_id": found["snapshot_id"]}, h
    )
    assert applied["mode"] == "ready", applied
    assert applied["ca_fingerprint"] == before["ca"], "another CA after the restore"
    problems = []
    if applied["report"]["differences"]:
        problems.append(f"after the restore: {differences(applied['report'])}")
    assert ctx.api.call("GET", "/setup/status")["mode"] == "ready"
    log("P15: database deleted, setup mode with a new code; restored from the catalog")

    ctx.relogin()  # sessions are not in the catalog: the same user, password and TOTP
    stacks = sorted(s["id"] for s in ctx.api.call("GET", "/stacks"))
    assert stacks == before["stacks"], "the restored stacks differ"

    def reconnected() -> bool:
        by_id = {n["id"]: n for n in ctx.api.call("GET", "/nodes")}
        return all(by_id[i]["connected"] for i in before["connected"])

    t0 = time.monotonic()
    wait_for("the connected nodes to reconnect on their own", reconnected, 240, every=2)
    took = time.monotonic() - t0
    assert agent_started(ctx, before["connected"]) == before["agents"], "an agent restarted"
    nodes = sorted(n["id"] for n in ctx.api.call("GET", "/nodes"))
    assert nodes == sorted(n["id"] for n in before["nodes"]), "the restored nodes differ"
    assert enrolments(ctx) == before["enrolments"], "a node enrolled again"
    for node in ctx.api.call("GET", "/nodes"):
        if node["id"] in before["revoked"]:
            assert node["status"] == "revoked" and not node["connected"], node
    log(
        f"P15: {len(before['connected'])} nodes reconnected {took:.0f}s after the sign-in, "
        "same agent containers, no new enrolment; revoked nodes still refused"
    )

    key = f"compose:{BAPP}"
    op = wait_final(ctx, back_up(ctx, key))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    skey = f"container:{BSINGLE}"
    op = wait_final(ctx, back_up(ctx, skey))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    repository_of(ctx, skey)
    report = ctx.api.call("POST", "/recovery/compare")["report"]
    if report["differences"]:
        problems.append(f"after two new copies: {differences(report)}")
    if problems:
        raise E2EError(
            f"P15: the comparison reports differences (before the loss: {before['diffs']}): "
            + "; ".join(problems)
        )
    log("P15: local and SFTP copies after the restore succeeded; comparison without difference")


# --- P17 ------------------------------------------------------------------------------------


def check_stores(ctx: Ctx, catalog: dict[str, Any], catalog_password: str) -> None:
    """P17 in the stores the API and log scans do not reach (see the module docstring)."""
    key = f"compose:{BAPP}"
    stack_id = ctx.stacks[key]
    versions = ctx.api.call("GET", f"/stacks/{stack_id}/definitions")
    items = versions["items"] if isinstance(versions, dict) else versions
    latest = max(int(v["version"]) for v in items)
    for v in items:
        ctx.api.call("GET", f"/stacks/{stack_id}/definitions/{v['version']}")
    clear = ctx.api.call(
        "POST",
        f"/stacks/{stack_id}/definitions/{latest}/reveal",
        headers={STEP_UP: ctx.totp.next_code()},
        clear=True,
    )
    assert DEFINITION_CANARY in json.dumps(clear), "the canary is not in the clear view"
    ctx.api.call("GET", "/audit/export?format=csv", raw=True)
    ctx.api.call("GET", "/audit/export?format=json", raw=True)

    values = [
        *ctx.hidden,
        catalog_password,
        ctx.master_key,
        ctx.master_key.replace("-", ""),
        *(repo_password(ctx.master_key, r) for r in ctx.repos.values()),
    ]
    check_no_leak("the catalog copy", json.dumps(catalog), values)
    files = data_volume(ctx, "cat /d/ferryway.sqlite* /d/backups/* 2>/dev/null; true")
    assert files, "nothing read from the data volume"
    check_no_leak("the database files", files, values)
    repos = repository_folders(ctx)
    for repo_id in repos:
        out = plain_restic(
            ctx,
            repo_password(ctx.master_key, repo_id),
            f"{BACKUP_DIR}/{ROOT}/repos/{repo_id}",
            f"{RESTIC} snapshots --json",
        )
        check_no_leak(f"the snapshots of repository {repo_id}", out, values)
    log(
        f"P17: canary only in the clear view; nothing in the catalog, the database files, "
        f"the audit exports or the metadata of {len(repos)} repositories"
    )


def repository_folders(ctx: Ctx) -> list[str]:
    """Repository folders on the local destination."""
    return busybox(ctx, f"{ctx.stack.project}_backup:/b:ro", f"ls /b/{ROOT}/repos").decode().split()


# --- scenario -----------------------------------------------------------------------------------


def test_recovery(ctx: Ctx) -> None:
    t0 = time.monotonic()
    key = f"compose:{BAPP}"
    stack_id = ctx.stacks[key]
    node_id = ctx.api.call("GET", f"/stacks/{stack_id}")["node_id"]
    node = next(n for n in ctx.nodes.values() if n.id == node_id)
    want = volume_tree(node.engine, BAPP_VOLUME)
    op_id = back_up(ctx, key)
    op = wait_final(ctx, op_id)
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"], op["detail"])
    copy = copy_of(ctx, key, op_id)
    repository_of(ctx, key)

    # A fresh catalog copy on every destination, then the state to find again.
    results = ctx.api.call("POST", "/recovery/catalog/copy", {})["results"]
    assert results and all(r["ok"] for r in results), results
    baseline = ctx.api.call("POST", "/recovery/compare")["report"]
    nodes = ctx.api.call("GET", "/nodes")
    connected = sorted(n["id"] for n in nodes if n["connected"])
    before = {
        "nodes": nodes,
        "connected": connected,
        "revoked": [n["id"] for n in nodes if n["status"] == "revoked"],
        "stacks": sorted(s["id"] for s in ctx.api.call("GET", "/stacks")),
        "agents": agent_started(ctx, connected),
        "enrolments": enrolments(ctx),
        "ca": ca_fingerprint(node.pem.ca),
        "diffs": differences(baseline),
    }
    log(
        f"catalog copied to {len(results)} destinations; before the loss: "
        f"{len(before['connected'])} nodes connected, comparison {before['diffs'] or 'clean'}"
    )

    ctx.stack.compose("stop", "-t", "10", "app", "caddy")
    catalog, catalog_password = check_p16(ctx, stack_id, copy, want)
    check_p15(ctx, before)
    check_stores(ctx, catalog, catalog_password)
    log(f"recovery checks took {time.monotonic() - t0:.0f}s")
