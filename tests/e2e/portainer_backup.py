"""End-to-end checks of the backup of Portainer's configuration (Part 2 of
docs/dev/phase2-portainer-design.md), part of ``./dev e2e``, on a real Portainer CE:
``FW_PORTAINER_VERSION=2.39`` for the older line. ``FW_E2E_PART=portainer-backup`` runs the setup
and this part only.

One node of its own, with Portainer, its local environment and one stack made there with a known
environment value.

- PC1: a scheduled copy at its time and one made at once. The known value, Portainer's API key and
  the file's password are nowhere in clear: not on the destination, not in the central's data
  folder, not in its logs.
- PC2: the archive is downloaded and its password shown; the Portainer is thrown away with its data,
  a new one of the same version takes the file and the password as a person does on its first page:
  the stack, its value, the user and Ferryway's API key are back.
- PC3: with Portainer off a backup fails, its alert is open with the reason; with Portainer back the
  next good copy closes it.
- PC4: with the central stopped, ``ferryway-recover`` gives both passwords and plain restic gives
  the file PC2 restored, byte by byte: the commands of the user manual's recovery page."""

import hashlib
import json
import re
import secrets
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from backup import (
    BACKUP_DIR,
    ROOT,
    STEP_UP,
    Ctx,
    enrol,
    in_backup_folder,
    start_central,
    wait_nodes_connected,
)
from fwe2e import BUSYBOX_IMAGE, E2EError, Engine, ensure_images, env, log, sh, wait_for
from fwportainer import ADMIN, Portainer
from recovery import password_from_tool, plain_restic

INSTANCE = "portainer-config-example"
STACK = "fw-e2e-capp"
COMPOSE = f"""services:
  app:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "infinity"]
    init: true
    environment:
      APP_TOKEN: ${{APP_TOKEN}}
"""


def post_raw(ctx: Ctx, path: str) -> bytes:
    """A download: ``Api.call`` reads text only. The body is encrypted by Portainer."""
    req = urllib.request.Request(  # noqa: S310
        f"{ctx.api.base}/api/v1{path}", data=b"", method="POST"
    )
    req.add_header("X-Requested-With", "ferryway")
    req.add_header(STEP_UP, ctx.totp.next_code())
    try:
        with ctx.api.opener.open(req, timeout=60) as resp:
            body: bytes = resp.read()
            return body
    except urllib.error.HTTPError as err:
        raise E2EError(f"POST {path} -> {err.code}: {err.read()[:200]!r}") from None


class Lab:
    def __init__(self, ctx: Ctx, engine: Engine, portainer: Portainer, instance: str) -> None:
        self.ctx, self.engine, self.portainer = ctx, engine, portainer
        self.instance = instance
        self.base = f"/portainer-instances/{instance}"

    def state(self) -> dict[str, Any]:
        out: dict[str, Any] = self.ctx.api.call("GET", f"{self.base}/backups")
        return out

    def back_up(self) -> dict[str, Any]:
        """Now; returns the operation at its end."""
        op_id = self.ctx.api.call("POST", f"{self.base}/backups", expect=202)["operation_id"]

        def ended() -> dict[str, Any] | None:
            op: dict[str, Any] = self.ctx.api.call("GET", f"/operations/{op_id}")
            return op if op["state"] not in ("waiting", "running") else None

        return wait_for("the Portainer backup to end", ended, 90, every=0.5)

    def alerts(self, state: str) -> list[dict[str, Any]]:
        items = self.ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]
        return [a for a in items if a["event"] == "portainer_backup_failed"]


def set_up(ctx: Ctx, work: Path, value: str) -> Lab:
    engine = ctx.stack.start_engine(Engine(ctx.stack.project, "pnode"))
    engine.load(env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)
    portainer = Portainer(engine)
    ensure_images(portainer.image)
    portainer.start()
    ctx.hidden += [portainer.api_key, portainer.password, value]
    local = portainer.add_local_environment("fw-e2e-local-p")
    portainer.wait_environment_up(local)
    enrol(ctx, engine, "node-example-p", "agent-p", work)
    portainer.create_stack(local, STACK, COMPOSE, {"APP_TOKEN": value})
    cert = ctx.api.call("POST", "/portainer-instances/certificate", {"url": portainer.url})
    body = {
        "name": INSTANCE,
        "url": portainer.url,
        "api_key": portainer.api_key,
        "pinned_cert_pem": cert["pem"],
    }
    made = ctx.api.call("POST", "/portainer-instances", body, {STEP_UP: ctx.totp.next_code()})
    return Lab(ctx, engine, portainer, str(made["id"]))


def check_nothing_in_clear(lab: Lab, values: list[str]) -> None:
    """The values, given on standard input, in no file of the destination and of ``data/``, and in
    no log of the central."""
    ctx = lab.ctx
    app = ctx.stack.container("app")
    # The first one is there, or the search itself would prove nothing.
    for value in ["SQLite format 3", *values]:
        found = sh(
            "docker", "run", "--rm", "-i", "--name", f"{ctx.stack.project}-grep",
            "--label", f"fw-e2e={ctx.stack.project}", "--network", "none",
            "--volumes-from", f"{app}:ro", BUSYBOX_IMAGE,
            "sh", "-c", f"cat > /tmp/v && grep -rlF -f /tmp/v /data {BACKUP_DIR} || true",
            stdin=value,
        ).stdout  # fmt: skip
        if value == "SQLite format 3":
            assert "/data/ferryway.sqlite" in found.split(), "the search does not see the files"
            continue
        assert not found.strip(), f"a secret is in clear in {found.split()}"
        assert value not in ctx.stack.logs(app), "a secret is in the central's log"
    spool = sh("docker", "exec", app, "ls", "/data/spool").stdout.split()
    assert spool == [], "the spool was not emptied"


def check_copies(lab: Lab, value: str) -> dict[str, Any]:
    """PC1; returns the copy made at once."""
    ctx = lab.ctx
    assert lab.state()["settings"]["at"] == "04:00", "the defaults"
    code = ctx.totp.next_code()  # first: it may wait for a fresh one
    # The first whole minute at least 20 seconds away; the installation's time zone is UTC.
    at = (datetime.now(UTC) + timedelta(seconds=80)).replace(second=0, microsecond=0)
    settings = {
        "enabled": True,
        "at": f"{at:%H:%M}",
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "keep": {"keep_last": 3, "daily": 7, "weekly": 0, "monthly": 0, "yearly": 0},
    }
    ctx.api.call("PUT", f"{lab.base}/backup-settings", settings, {STEP_UP: code})
    due = datetime.fromisoformat(lab.state()["next_run_at"])
    assert due == at, (due, at)

    def made() -> list[dict[str, Any]] | None:
        state = lab.state()  # the run goes on to the next destination after the first copy
        return state["copies"] or None if not state["running"] else None

    [scheduled] = wait_for("the scheduled copy", made, 180, every=2)
    assert len(scheduled["destinations"]) == 2, scheduled["destinations"]
    made_at = datetime.fromisoformat(scheduled["created_at"])
    assert timedelta(0) <= made_at - due < timedelta(minutes=2), (due, made_at)
    op = lab.back_up()
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
    state = lab.state()
    copies = state["copies"]
    assert len(copies) == 2 and copies[1] == scheduled, len(copies)
    for copy in copies:
        assert copy["status"] == "ok" and copy["portainer_version"] == lab.portainer.version
        assert ctx.destination in [d["destination_id"] for d in copy["destinations"]]
        assert copy["moved_since"] == []
    assert all(t["failure_code"] is None for t in state["targets"]), state["targets"]
    folders = in_backup_folder(ctx, f"ls /b/{ROOT}/portainer").split()
    assert folders == [lab.instance], folders
    check_nothing_in_clear(lab, [value, lab.portainer.api_key])
    log("PC1: a scheduled copy at its time and one at once; no known value in clear")
    newest: dict[str, Any] = copies[0]
    return newest


def restore_portainer(portainer: Portainer, archive: bytes, password: str) -> None:
    """What a person does on the first page of a new Portainer: file, password, setup token."""
    logs = portainer.engine.docker("logs", portainer.container, check=False)
    text = re.sub(r"\x1b\[[0-9;]*m", "", logs.stdout + logs.stderr)
    token = re.search(r"setup_token=\[?([A-Za-z0-9_-]+)", text)
    if token is None:
        raise E2EError("the new Portainer's log has no setup token")
    boundary = "fw-e2e-" + secrets.token_hex(8)
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="password"\r\n\r\n{password}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            'filename="portainer-backup.tar.gz.encrypted"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + archive
        + f"\r\n--{boundary}--\r\n".encode()
    )
    req = urllib.request.Request(  # noqa: S310
        portainer.url + "/api/restore",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Setup-Token": token.group(1),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120, context=portainer.tls()) as resp:  # noqa: S310
            assert resp.status in (200, 204), resp.status
    except urllib.error.HTTPError as err:
        raise E2EError(f"POST /api/restore -> {err.code}: {err.read()[:200]!r}") from None


def check_restore(lab: Lab, copy: dict[str, Any], value: str) -> tuple[bytes, str]:
    """PC2; returns the archive and its password."""
    ctx, portainer = lab.ctx, lab.portainer
    run = f"{lab.base}/backups/{copy['run_id']}"
    archive = post_raw(ctx, f"{run}/download")
    assert hashlib.sha256(archive).hexdigest() == copy["sha256"], "another file"
    assert len(archive) == copy["size_bytes"] and archive.startswith(b"AES256-GCM")
    answer = ctx.api.call(
        "POST", f"{run}/password", headers={STEP_UP: ctx.totp.next_code()}, clear=True
    )
    password = str(answer["password"])
    ctx.hidden.append(password)
    check_nothing_in_clear(lab, [password])

    key, engine = portainer.api_key, lab.engine
    engine.docker("rm", "-f", "-v", portainer.container)
    engine.docker("volume", "rm", "fw-e2e-portainer-data")
    portainer.run_empty()
    restore_portainer(portainer, archive, password)

    def back() -> dict[str, Any] | None:
        portainer.forget_certificate()
        try:
            stacks = portainer.call("GET", "/api/stacks", auth={"X-API-Key": key})
        except (OSError, E2EError):
            return None
        return next((s for s in stacks if s["Name"] == STACK), None)

    record = wait_for("the restored Portainer with its stack", back, 60, every=1)
    values = {e["name"]: e["value"] for e in record["Env"]}
    assert values == {"APP_TOKEN": value}, sorted(values)
    login = {"Username": ADMIN, "Password": portainer.password}
    assert portainer.call("POST", "/api/auth", login, auth={})["jwt"], "the old user"
    tested = ctx.api.call("POST", f"{lab.base}/test")
    assert tested["version"] == portainer.version, tested
    log("PC2: a new Portainer took the file and its password: stack, value, user and key are back")
    return archive, password


def check_failure(lab: Lab) -> None:
    """PC3."""
    ctx, engine = lab.ctx, lab.engine
    copies = len(lab.state()["copies"])
    engine.docker("stop", "-t", "5", lab.portainer.container)
    op = lab.back_up()
    assert (op["state"], op["failure_reason"]) == ("failed", "unreachable"), op["failure_reason"]
    [alert] = lab.alerts("open")
    assert alert["severity"] == "high" and alert["params"]["reason"] == "unreachable", alert
    assert alert["params"]["portainer"] == INSTANCE
    state = lab.state()
    assert {t["failure_code"] for t in state["targets"]} == {"unreachable"}
    assert len(state["copies"]) == copies, "a failure is not a copy"
    engine.docker("start", lab.portainer.container)

    def up() -> bool:
        try:
            lab.portainer.call("GET", "/api/status", auth={})
        except (OSError, E2EError):
            return False
        return True

    wait_for("Portainer to answer again", up, 90, every=1)
    op = lab.back_up()
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
    assert lab.alerts("open") == [] and [a["id"] for a in lab.alerts("closed")] == [alert["id"]]
    sink = ctx.alerts
    assert sink is not None
    wait_for(
        "the alert on the webhook",
        lambda: any(d.event == "portainer_backup_failed" for d in sink.deliveries),
        60,
        every=1,
    )
    log("PC3: Portainer off: failed with its reason and an alert; back: a copy closed it")


def check_offline(lab: Lab, run_id: str, archive: bytes, password: str) -> None:
    """PC4."""
    ctx = lab.ctx
    up = {n["id"] for n in ctx.api.call("GET", "/nodes") if n["connected"]}
    ctx.stack.compose("stop", "app", "caddy")
    try:
        repo = password_from_tool(ctx, "repo-password", "--repository", lab.instance)
        file = password_from_tool(ctx, "portainer-backup-password", "--instance", lab.instance)
        assert file == password, "another password than the one Portainer took"
        repository = f"{BACKUP_DIR}/{ROOT}/portainer/{lab.instance}"
        restic = "restic --no-lock --no-cache"
        found = json.loads(plain_restic(ctx, repo, repository, f"{restic} snapshots --json"))
        [snapshot] = [s["id"] for s in found if f"fw-run={run_id}" in s["tags"]]
        out = plain_restic(
            ctx, repo, repository, f"{restic} dump {snapshot} /portainer-backup.tar.gz.encrypted"
        )
        assert out == archive, "restic gives another file"
    finally:
        start_central(ctx)
    # The recovery comes next and backs up at once: a node still away would queue that backup.
    wait_nodes_connected(ctx, [n for n in ctx.nodes.values() if n.id in up])
    log("PC4: central stopped; ferryway-recover and plain restic give the same file and password")


def test_portainer_backup(ctx: Ctx, work: Path) -> None:
    t0 = time.monotonic()
    value = "e2e-config-" + secrets.token_urlsafe(18)
    lab = set_up(ctx, work, value)
    copy = check_copies(lab, value)
    archive, password = check_restore(lab, copy, value)
    check_failure(lab)
    check_offline(lab, copy["run_id"], archive, password)
    log(f"Portainer configuration backup checks took {time.monotonic() - t0:.0f}s")
