"""End-to-end checks of the recovery (stage 11), part of ``./dev e2e`` (``backup.py``), run last.

Acceptance tests of phase 1 closed here, with real containers only:

- P16: with the central stopped, the offline tool ``ferryway-recover`` (built from
  ``tools/recover`` by ``./dev e2e``; the master key on standard input only) and plain restic
  0.20.0 run the procedure of the user manual's recovery page ("Without Ferryway"): the catalog
  password, the newest catalog dumped from the local destination, the stack's repository found
  in its ``repositories`` table (and among the repository folders), the copy chosen in its
  ``backup_copies`` table (complete, with data, kind ``scheduled`` or ``manual``: never restic's
  ``latest``), the repository password (a bad key refused; another installation's key gives a
  password restic refuses), the copy's data snapshot listed and its manifest read (the metadata
  snapshot of the same backup, also found by its ``fw-op`` tag), the volume restored by snapshot
  id into a scratch folder and straight into a new Docker volume: both the same file tree as
  when the copy was made.
- P15: the central's database (the SQLite file with its ``-wal`` and ``-shm``) and its master
  key file deleted, the central started again: it is in setup mode with a new setup code;
  "restore an existing installation" through the API with the typed master key and the local
  destination (a wrong key refused first, without echoing it) leaves setup mode, writes the key
  file again, and the comparison with the destinations reports no difference. The same user
  signs in with the same password and TOTP; both alert channels deliver their tests again;
  every node that was connected reconnects on its own (agent containers not restarted, no new
  enrolment) and a revoked node's certificate is refused on the agent channel as revoked. When
  the build has the recovery hold (owner decision of 11 Dec), backups and catalog copies are
  refused with ``recovery_hold`` and its alert is open and delivered until an administrator
  confirms (step-up code) that the old central is off. Then a backup to the local destination
  and one to the SFTP destination (its password comes back encrypted in the catalog) succeed,
  and a second comparison is still clean.
- P17, places the earlier checks do not reach: the definition canary planted in the Compose
  fixture is in the clear view (positive control) and nowhere else: not in the masked views,
  the audit exports (CSV and JSON), the catalog, the database files of the data volume (the
  original ones, read as soon as the central stops, and the rebuilt ones), the restic metadata
  of every repository (tags, hosts, paths); nor are the repository and catalog passwords, the
  node keys, the SFTP password, the Portainer key, the master key or the definition note (a
  value masking leaves visible, shown by the masked view: positive control).
  ``backup.check_leaks`` then scans every API answer, log and delivered alert of the run.
"""

import base64
import hashlib
import json
import os
import re
import socket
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
    DEFINITION_NOTE,
    RESTIC,
    RESTIC_IMAGE,
    ROOT,
    STEP_UP,
    Ctx,
    NodeFiles,
    back_up,
    data_request,
    repository_of,
    wait_final,
)
from fwe2e import (
    AGENT_HOST,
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
# The recovery hold (owner decision of 11 Dec) in the source tree: when present, P15 requires it.
HOLD_SOURCE = Path(__file__).resolve().parents[2] / "central/src/ferryway_central/recovery/hold.py"
CLOSE_REFUSED = 4403  # the agent channel's close code for an unknown or revoked node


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


def run_restic(
    ctx: Ctx, password: str, repository: str, script: str, mounts: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[bytes]:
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
    return subprocess.run(cmd, env=environment, capture_output=True, check=False)  # noqa: S603


def plain_restic(
    ctx: Ctx, password: str, repository: str, script: str, mounts: tuple[str, ...] = ()
) -> bytes:
    """:func:`run_restic`, its standard output; a failure raises (password masked)."""
    result = run_restic(ctx, password, repository, script, mounts)
    if result.returncode != 0:
        tail = result.stderr.decode(errors="replace")[-600:].replace(password, "***")
        raise E2EError(f"restic for {repository} failed ({result.returncode}): {tail}")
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


def chosen_copy(catalog: dict[str, Any], repo_id: str) -> dict[str, Any]:
    """The copy the manual has the reader pick in the catalog's ``backup_copies`` table: the
    newest complete one with data, of kind ``scheduled`` or ``manual`` (``pre_restore`` is a
    restore's safety copy)."""
    copies = [
        c
        for c in table(catalog, "backup_copies")
        if str(c["repository_id"]) == repo_id
        and c["status"] in ("ok", "meta_pending")
        and c["complete"]
        and not c.get("definition_only")
        and c["kind"] in ("scheduled", "manual")
    ]
    assert copies, "the catalog has no complete copy with data in the repository"
    return max(copies, key=lambda c: str(c["snapshot_time"] or ""))


def check_p16(
    ctx: Ctx, stack_id: str, copy: dict[str, Any], want: Tree
) -> tuple[dict[str, Any], str]:
    """P16, with the central stopped; returns the dumped catalog and the catalog password.

    The restic commands are those of the user manual's recovery page ("Without Ferryway",
    steps 1 to 3): the data snapshot is the id the catalog records, never ``latest`` (a node
    appends to its own repository: restic's newest snapshot can be one the catalog does not
    know, a safety copy or a definition-only copy). The step that restores straight into a
    Docker volume with the restic image is the proposed addition to that page. The only other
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
    # The stack has two destinations (``seconddest``), each with a repository of its own.
    by_destination = {str(r["destination_id"]): str(r["id"]) for r in repos}
    assert len(repos) == 2, repos
    assert set(by_destination) == {ctx.destination, ctx.sftp_destination}, repos
    repo_id = by_destination[ctx.destination]
    assert repo_id == ctx.repos[f"compose:{BAPP}"], "the catalog names another repository"
    chosen = chosen_copy(catalog, repo_id)
    snap = str(chosen["data_snapshot_id"])
    assert snap == copy["data_snapshot_id"], "the catalog's newest copy is not the copy just made"
    meta = str(chosen["meta_snapshot_id"] or "")
    assert meta, "the catalog has no metadata snapshot for the copy"
    repository = f"{BACKUP_DIR}/{ROOT}/repos/{repo_id}"
    # Step 1, without the catalog: the repository folders are the repository ids.
    assert repo_id in repository_folders(ctx), "the repository folder is missing"

    # Step 2: open the repository. The tool cannot check a key: a well-formed key of another
    # installation gives a password all the same (exit 0), and restic refuses it.
    other = wrong_master_key()
    ctx.hidden.append(other)
    wrong = recover(ctx, "repo-password", "--repository", repo_id, key=other)
    assert wrong.returncode == 0 and wrong.stdout.strip(), (wrong.returncode, wrong.stderr)
    wrong_password = wrong.stdout.strip()
    ctx.hidden.append(wrong_password)
    refused = run_restic(ctx, wrong_password, repository, f"{RESTIC} snapshots")
    assert refused.returncode != 0, "the repository opened with another key's password"
    reason = refused.stderr.decode(errors="replace")
    assert "wrong password or no key found" in reason, reason[-300:]
    password = password_from_tool(ctx, "repo-password", "--repository", repo_id)
    # The same derivation as the central's (P4 checks it against the shared test vectors).
    assert password == repo_password(ctx.master_key, repo_id)

    def snapshots(args: str) -> list[dict[str, Any]]:
        script = f"{RESTIC} snapshots --json {args}"
        found: list[dict[str, Any]] = json.loads(plain_restic(ctx, password, repository, script))
        return found

    data = {s["id"]: s for s in snapshots("--tag fw-kind=data")}
    assert snap in data, "the catalog's data snapshot is not in the repository"
    metas = {s["id"]: s for s in snapshots("--tag fw-kind=meta")}
    assert meta in metas, "the catalog's metadata snapshot is not in the repository"
    # Without the catalog: both snapshots of one backup carry its fw-op tag.
    op_tags = {t for t in data[snap].get("tags") or [] if t.startswith("fw-op=")}
    assert len(op_tags) == 1, data[snap].get("tags")
    paired = [i for i, m in metas.items() if op_tags & set(m.get("tags") or [])]
    assert paired == [meta], (paired, meta)
    manifest = json.loads(
        plain_restic(ctx, password, repository, f"{RESTIC} dump {meta} /ferryway/manifest.json")
    )
    assert manifest["stack"]["id"] == stack_id, manifest["stack"]
    assert manifest["stack"].get("name") == BAPP, manifest["stack"]
    assert manifest["data_snapshot_id"] == snap, "the manifest of another copy"
    paths = {i.get("path_in_snapshot") for i in manifest["items"]}
    assert f"/data/volumes/{BAPP_VOLUME}" in paths, "the manifest does not list the volume"

    # Step 3: the snapshot's volumes, then the volume restored into a folder (a tmpfs here).
    out = plain_restic(ctx, password, repository, f"{RESTIC} ls {snap} /data/volumes").decode()
    assert f"/data/volumes/{BAPP_VOLUME}" in out.split(), "the volume is not in the copy"
    folder = f"/restore/{BAPP_VOLUME}"
    tree = plain_restic(
        ctx,
        password,
        repository,
        f'{RESTIC} restore -q "{snap}:/data/volumes/{BAPP_VOLUME}" --target {folder} && '
        + TREE_SCRIPT.replace('"$1"', folder),
    )
    assert_same("the folder restored with plain restic", parse_tree(tree.decode()), want)
    # The same snapshot straight into a new Docker volume with the restic image.
    volume = f"{ctx.stack.project}-recovered"
    sh("docker", "volume", "create", "--label", f"fw-e2e={ctx.stack.project}", volume)
    plain_restic(
        ctx,
        password,
        repository,
        f'{RESTIC} restore -q "{snap}:/data/volumes/{BAPP_VOLUME}" --target /dst',
        ("-v", f"{volume}:/dst"),
    )
    assert_same("the volume restored with the offline tool", host_volume_tree(ctx, volume), want)
    log(
        "P16: central stopped; ferryway-recover + plain restic with the manual's commands: "
        "catalog read, repository and copy found in it, manifest read, another key's password "
        f"refused; the copy restored by snapshot id into a folder and into a new Docker volume, "
        f"{len(want.sums)} files identical"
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


def channel_refusal(files: NodeFiles) -> tuple[int, str]:
    """Open the agent channel (``/agent/v1/channel``, a WebSocket through the agent port) with a
    node's certificate, as its agent does; the central's answer: the HTTP status when the
    handshake is refused, else the code and reason of the close frame it sends."""
    tls = ssl.create_default_context(cafile=files.ca)
    tls.load_cert_chain(files.cert, files.key)
    nonce = base64.b64encode(os.urandom(16)).decode()
    request = (
        "GET /agent/v1/channel HTTP/1.1\r\n"
        f"Host: {AGENT_HOST}:8443\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    with (
        socket.create_connection((AGENT_HOST, 8443), timeout=30) as raw,
        tls.wrap_socket(raw, server_hostname=AGENT_HOST) as conn,
    ):
        conn.sendall(request.encode())
        reader = conn.makefile("rb")
        status = reader.readline().split()
        code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 0
        if code != 101:
            return code, ""
        while reader.readline() not in (b"\r\n", b""):
            pass
        while True:  # frames from the server: not masked unless the bit says so
            head = reader.read(2)
            if len(head) < 2:
                return 0, "closed without a close frame"
            opcode, length = head[0] & 0x0F, head[1] & 0x7F
            if length == 126:
                length = int.from_bytes(reader.read(2), "big")
            elif length == 127:
                length = int.from_bytes(reader.read(8), "big")
            mask = reader.read(4) if head[1] & 0x80 else b""
            payload = reader.read(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                close = int.from_bytes(payload[:2], "big") if len(payload) >= 2 else 0
                return close, payload[2:].decode(errors="replace")


def check_revoked(ctx: Ctx, before: dict[str, Any], full_run: bool) -> int:
    """Every revoked node this part enrolled: still revoked and not connected in the rebuilt
    central, and its certificate refused on the agent channel as revoked. A full run revokes
    node D in P3, so it must have one."""
    revoked = [n for n in ctx.nodes.values() if n.id in before["revoked"]]
    if full_run:
        assert revoked, "a full run has no revoked node to check"
    by_id = {n["id"]: n for n in ctx.api.call("GET", "/nodes")}
    tried = 0
    for node in revoked:
        state = by_id[node.id]
        assert state["status"] == "revoked" and not state["connected"], state
        code, reason = channel_refusal(node.pem)
        assert code == CLOSE_REFUSED and "revoked" in reason, (node.name, code, reason)
        # The data path on the node's own repositories, as in P3. Without a backup in progress
        # any node is refused there (no grant): the channel's "revoked" above is what tells.
        own = [
            r
            for key, sid in ctx.stacks.items()
            if key in ctx.repos
            for r in ctx.api.call("GET", f"/repositories?stack_id={sid}")
            if r["node_name"] == node.name
        ]
        for r in own:
            path = f"/repo/{r['destination_id']}/{r['id']}/config"
            assert data_request(node.pem, "GET", path) == 403, (node.name, path)
        tried += len(own)
    if full_run:  # node D has one; the node that the migration part revokes has none left
        assert tried, "no repository of a revoked node to try"
    return len(revoked)


def recovery_hold(ctx: Ctx) -> bool:
    """The recovery hold (owner decision of 11 Dec), when this build has it: right after the
    restore, "back up now" and "copy now" are refused with ``recovery_hold`` and its alert is
    open and delivered to both channels; an administrator's confirmation (step-up code) that
    the old central is off releases it and closes the alert. False when the build has none."""
    state = ctx.api.call("GET", "/recovery/hold", expect=(200, 404))
    if not isinstance(state, dict) or "held" not in state:
        if HOLD_SOURCE.exists():
            raise E2EError("the source has the recovery hold but GET /recovery/hold is missing")
        log("P15: this build has no recovery hold (GET /recovery/hold missing): not checked")
        return False
    assert state["held"] is True, state
    stack_id = ctx.stacks[f"compose:{BAPP}"]
    refused = ctx.api.call("POST", f"/stacks/{stack_id}/backup", expect=409)
    assert "recovery_hold" in json.dumps(refused), refused
    refused = ctx.api.call("POST", "/recovery/catalog/copy", {}, expect=409)
    assert "recovery_hold" in json.dumps(refused), refused

    def hold_alerts(state: str) -> list[dict[str, Any]]:
        items = ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]
        return [a for a in items if a["event"] == "recovery_hold"]

    assert len(hold_alerts("open")) == 1, hold_alerts("open")
    if ctx.alerts is not None:
        ctx.alerts.wait_real("recovery_hold")
    released = ctx.api.call(
        "POST", "/recovery/hold/confirm", headers={STEP_UP: ctx.totp.next_code()}
    )
    assert released["held"] is False, released
    assert ctx.api.call("GET", "/recovery/hold")["held"] is False
    assert not hold_alerts("open") and hold_alerts("closed"), "the hold's alert is still open"
    log(
        "P15: recovery hold: backup and catalog copy refused, alert open and delivered; "
        "released by the administrator's confirmation (step-up code)"
    )
    return True


def differences(report: dict[str, Any]) -> list[str]:
    return [
        f"{d['kind']} {d.get('repository_id') or d.get('destination') or ''}"
        for d in report["differences"]
    ]


def check_p15(ctx: Ctx, before: dict[str, Any], full_run: bool) -> None:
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
    if ctx.alerts is not None:
        ctx.alerts.mark_restore()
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
    if ctx.alerts is not None:
        ctx.alerts.after_restore(ctx)  # the channels and their secrets came back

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
    revoked = check_revoked(ctx, before, full_run)
    log(
        f"P15: {len(before['connected'])} nodes reconnected {took:.0f}s after the sign-in, "
        "same agent containers, no new enrolment; "
        + (f"{revoked} revoked node(s) refused on the agent channel" if revoked else "none revoked")
    )

    recovery_hold(ctx)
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


def check_stores(ctx: Ctx, catalog: dict[str, Any], catalog_password: str, old_db: bytes) -> None:
    """P17 in the stores the API and log scans do not reach (see the module docstring);
    ``old_db``: the database files as the central left them when it stopped."""
    key = f"compose:{BAPP}"
    stack_id = ctx.stacks[key]
    versions = ctx.api.call("GET", f"/stacks/{stack_id}/definitions")
    items = versions["items"] if isinstance(versions, dict) else versions
    latest = max(int(v["version"]) for v in items)
    masked = [ctx.api.call("GET", f"/stacks/{stack_id}/definitions/{v['version']}") for v in items]
    # Positive control of the scans of DEFINITION_NOTE: masking leaves it visible.
    assert DEFINITION_NOTE in json.dumps(masked), "the definition note is not in the masked view"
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
        DEFINITION_NOTE,
        catalog_password,
        ctx.master_key,
        ctx.master_key.replace("-", ""),
        *(repo_password(ctx.master_key, r) for r in ctx.repos.values()),
    ]
    check_no_leak("the catalog copy", json.dumps(catalog), values)
    check_no_leak("the database files before the loss", old_db, values)
    files = data_volume(ctx, "cat /d/ferryway.sqlite* /d/backups/* 2>/dev/null; true")
    # Recent rows may sit in the write-ahead log only: the files together hold the data.
    assert BAPP.encode() in files, "the rebuilt database files lack the stack name: scan not valid"
    check_no_leak("the rebuilt database files", files, values)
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
        "P17: canary only in the clear view, note only in the definition views; nothing in the "
        "catalog, the database files (before the loss and rebuilt), the audit exports or the "
        f"metadata of {len(repos)} repositories"
    )


def repository_folders(ctx: Ctx) -> list[str]:
    """Repository folders on the local destination."""
    return busybox(ctx, f"{ctx.stack.project}_backup:/b:ro", f"ls /b/{ROOT}/repos").decode().split()


# --- scenario -----------------------------------------------------------------------------------


def test_recovery(ctx: Ctx, full_run: bool) -> None:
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
    # The database the whole run wrote, before P15 deletes it (P17 scans it).
    old_db = data_volume(ctx, "cat /d/ferryway.sqlite*")
    assert BAPP.encode() in old_db, "the database files lack the stack name: scan not valid"
    catalog, catalog_password = check_p16(ctx, stack_id, copy, want)
    check_p15(ctx, before, full_run)
    check_stores(ctx, catalog, catalog_password, old_db)
    log(f"recovery checks took {time.monotonic() - t0:.0f}s")
