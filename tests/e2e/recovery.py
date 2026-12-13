"""End-to-end checks of the recovery (stage 11), part of ``./dev e2e`` (``backup.py``), run last.

Acceptance tests of phase 1 closed here, with real containers only:

- P16: with the central stopped, the offline tool ``ferryway-recover`` (built from
  ``tools/recover`` by ``./dev e2e``; the master key on standard input only) and plain restic
  0.20.0 run the commands of ``docs/recovery.md`` ("Without Ferryway"): the catalog password,
  the newest catalog dumped from the local destination, the stack's repository found in its
  ``repositories`` table (and among the repository folders), the repository password (a bad
  key refused; another installation's key gives a password restic refuses), ``ls`` and the
  manifest of the newest copy by ``latest`` and the ``fw-kind`` tags, the volume restored into
  a scratch folder and straight into a new Docker volume: both the same file tree as when the
  copy was made.
- P15: the central's database (the SQLite file with its ``-wal`` and ``-shm``) and its master
  key file deleted, the central started again: it is in setup mode with a new setup code;
  "restore an existing installation" through the API with the typed master key and the local
  destination (a wrong key refused first, without echoing it) leaves setup mode, writes the key
  file again, and the comparison with the destinations reports no difference. The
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
KEY_FILE = "master.key"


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
    ctx: Ctx,
    password: str,
    repository: str,
    script: str,
    mounts: tuple[str, ...] = (),
    check: bool = True,
) -> bytes:
    """A shell script in a throw-away restic 0.20.0 container on the test host, the local
    destination's folder mounted read-only, the password in the environment only. With
    ``check=False`` a failure returns ``b""`` instead of raising."""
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
        if not check:
            return b""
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


def newest_copy(catalog: dict[str, Any], repo_id: str) -> dict[str, Any]:
    copies = [c for c in table(catalog, "backup_copies") if str(c["repository_id"]) == repo_id]
    assert copies, "the catalog has no copy of the repository"
    return max(copies, key=lambda c: str(c["snapshot_time"] or ""))


def check_p16(
    ctx: Ctx, stack_id: str, copy: dict[str, Any], want: Tree
) -> tuple[dict[str, Any], str]:
    """P16, with the central stopped; returns the dumped catalog and the catalog password.

    The restic commands are those of docs/recovery.md ("Without Ferryway", steps 1 to 3a/3b):
    ``latest`` with the documented tags, the snapshot never taken from the API. The only
    differences: the password comes from the environment instead of ``--password-file``, and
    ``--no-lock --no-cache`` everywhere because the destination is mounted read-only here."""
    bad = recover(ctx, "repo-password", "--repository", ctx.repos[f"compose:{BAPP}"], key="x" * 52)
    assert bad.returncode == 1 and not bad.stdout, (bad.returncode, bad.stdout)
    catalog_password = password_from_tool(ctx, "catalog-password")
    # Step 1, with the catalog: list the catalog versions, save the newest.
    raw = plain_restic(
        ctx,
        catalog_password,
        CATALOG_REPO,
        f"{RESTIC} snapshots --tag ferryway-catalog >/dev/null && "
        f"{RESTIC} dump --tag ferryway-catalog latest /ferryway-catalog.json",
    )
    catalog = json.loads(raw)
    assert catalog["format"] == "ferryway-catalog", catalog.get("format")
    names = {str(r["id"]): r["name"] for r in table(catalog, "stacks")}
    assert names.get(stack_id) == BAPP, "the catalog's stacks table does not name the stack"
    repos = [r for r in table(catalog, "repositories") if str(r["stack_id"]) == stack_id]
    assert len(repos) == 1, repos
    repo_id = str(repos[0]["id"])
    assert repo_id == ctx.repos[f"compose:{BAPP}"], "the catalog names another repository"
    newest = newest_copy(catalog, repo_id)
    repository = f"{BACKUP_DIR}/{ROOT}/repos/{repo_id}"
    # Step 1, without the catalog: the repository folders are the repository ids.
    assert repo_id in repository_folders(ctx), "the repository folder is missing"

    # Step 2: open the repository. A well-formed key of another installation also gives a
    # password (the tool cannot check a key); restic refuses it.
    other = wrong_master_key()
    ctx.hidden.append(other)
    wrong = recover(ctx, "repo-password", "--repository", repo_id, key=other)
    if wrong.returncode == 0:
        ctx.hidden.append(wrong.stdout.strip())
        script = f"{RESTIC} snapshots -q && echo opened"
        opened = plain_restic(ctx, wrong.stdout.strip(), repository, script, check=False)
        assert b"opened" not in opened, "the repository opened with another key's password"
    else:
        assert not wrong.stdout, "the tool printed something for a key it refused"
    password = password_from_tool(ctx, "repo-password", "--repository", repo_id)
    # The same derivation as the central's (P4 checks it against the shared test vectors).
    assert password == repo_password(ctx.master_key, repo_id)
    out = plain_restic(
        ctx,
        password,
        repository,
        f"{RESTIC} snapshots >/dev/null && {RESTIC} ls latest --tag fw-kind=data /data/volumes",
    ).decode()
    assert f"/data/volumes/{BAPP_VOLUME}" in out.split(), "the volume is not in the newest copy"

    # Why the documented commands carry the tag: plain ``latest`` is the description snapshot.
    def snapshots(args: str) -> list[dict[str, Any]]:
        script = f"{RESTIC} snapshots --json {args}"
        found: list[dict[str, Any]] = json.loads(plain_restic(ctx, password, repository, script))
        return found

    untagged = snapshots("latest")
    assert "fw-kind=meta" in (untagged[0].get("tags") or []), untagged[0].get("tags")
    latest = snapshots("--tag fw-kind=data latest")
    assert len(latest) == 1, len(latest)
    assert latest[0]["id"] == newest["data_snapshot_id"], "latest is not the catalog's newest copy"
    assert latest[0]["id"] == copy["data_snapshot_id"], "latest is not the copy just made"
    # Without the catalog: the stack's description in the newest metadata snapshot.
    manifest = json.loads(
        plain_restic(
            ctx,
            password,
            repository,
            f"{RESTIC} dump --tag fw-kind=meta latest /ferryway/manifest.json",
        )
    )
    assert manifest["stack"]["id"] == stack_id, manifest["stack"]
    assert manifest["stack"].get("name") == BAPP, manifest["stack"]
    assert manifest["data_snapshot_id"] == latest[0]["id"], "the manifest of another copy"
    paths = {i.get("path_in_snapshot") for i in manifest["items"]}
    assert f"/data/volumes/{BAPP_VOLUME}" in paths, "the manifest does not list the volume"

    # Step 3a: restore the volume's folder into a scratch folder (a tmpfs here).
    folder = f"/restore/data/volumes/{BAPP_VOLUME}"
    tree = plain_restic(
        ctx,
        password,
        repository,
        f"{RESTIC} restore -q latest --tag fw-kind=data --target /restore "
        f"--include /data/volumes/{BAPP_VOLUME} && " + TREE_SCRIPT.replace('"$1"', folder),
    )
    assert_same("the folder restored with plain restic", parse_tree(tree.decode()), want)
    # Step 3b: restore it straight into a new Docker volume.
    volume = f"{ctx.stack.project}-recovered"
    sh("docker", "volume", "create", "--label", f"fw-e2e={ctx.stack.project}", volume)
    plain_restic(
        ctx,
        password,
        repository,
        f"{RESTIC} restore -q latest:/data/volumes/{BAPP_VOLUME} --tag fw-kind=data --target /dst",
        ("-v", f"{volume}:/dst"),
    )
    assert_same("the volume restored with the offline tool", host_volume_tree(ctx, volume), want)
    log(
        "P16: central stopped; ferryway-recover + plain restic with the documented commands: "
        "catalog read, repository found, manifest read, another key's password refused; newest "
        f"copy restored into a folder and into a new Docker volume, {len(want.sums)} files "
        "identical"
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
    """P15, from a stopped central: database and key file deleted, rebuilt from the typed key
    and a destination."""
    present = data_volume(ctx, "ls /d").decode().split()
    assert "ferryway.sqlite" in present and KEY_FILE in present, present
    # The database and the master key file: only the typed key and the destination are left.
    lost = (*DB_FILES, KEY_FILE)
    data_volume(ctx, "rm -f " + " ".join(f"/d/{f}" for f in lost), read_only=False)
    present = data_volume(ctx, "ls /d").decode().split()
    assert not set(lost) & set(present), present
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
    assert KEY_FILE in data_volume(ctx, "ls /d").decode().split(), "no master key file written"
    log(
        "P15: database and master key file deleted, setup mode with a new code; restored from "
        "the typed key and the catalog, key file written again"
    )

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
