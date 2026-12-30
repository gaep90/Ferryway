"""Stage 5 data path with the real programs (``./dev py-test-data``; skipped otherwise).

rclone 1.76.1, restic 0.20.0 and Caddy 2.11.9 are binaries copied out of their pinned images.
Everything runs in the test process's container: the central (SQLite or PostgreSQL), its
agent port application on a real local port, the supervised ``rclone serve restic
--append-only`` on a unix socket, and Caddy started with ``deploy/central/Caddyfile`` (only
its file locations, listening port and admin socket are rewritten for the test). The node is
plain restic with the node's enrolment key and certificate, over mutual TLS.

Grants come from real operation rows in progress (:func:`tests.destinations_fixtures.
start_operation`, which calls the production grant function): no test-only route exists.

Closes, through every layer: P9 (another node's repository is refused), P8 (forget, DELETE of
a snapshot, overwrite of an existing file: refused), P3 data part (revoking the node refuses
its next request), no operation no access, restore grants read-only (``--no-lock`` restore
works, backup refused); plus repository creation by the central, maintenance primitives and
the supervisor restart after SIGKILL.
"""

import contextlib
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import ssl
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import serialization

from ferryway_central import agent_endpoint, settings_store
from ferryway_central.__main__ import _AgentServer
from ferryway_central.db.models import OperationStatus
from ferryway_central.db.models_destinations import GrantMode
from ferryway_central.destinations import obscure, repositories, supervisor
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.operations import store
from tests.agents import EnrolledNode, add_node, wait_until
from tests.conftest import REPO_ROOT
from tests.destinations_fixtures import (
    Env,
    add_stack,
    central,
    create_destination,
    link_stack,
    local_form,
    start_operation,
    without_backup_sweep,
)
from tests.helpers import Clock, install_clock, step_up
from tests.ports import free_port

BIN = os.environ.get("FERRYWAY_TEST_BIN_DIR")
pytestmark = pytest.mark.skipif(
    not BIN, reason="needs ./dev py-test-data (real rclone, restic, caddy)"
)
SECRET_VALUE = 'test-only-pass, with:"$ space'  # noqa: S105 - fake test value


async def finish(runtime: Any, op_id: UUID, status: OperationStatus) -> None:
    """End an operation made by the test. Its node has no channel, so the stage 6 sweep may
    already have marked it "outcome unknown" (which keeps the grant); end it from there too."""
    done = await store.transition(
        runtime, op_id, None, status, from_=(*store.OPEN, OperationStatus.UNKNOWN.value)
    )
    assert done


def _bin(name: str) -> Path:
    assert BIN is not None
    return Path(BIN) / name


def test_obscure_matches_real_rclone() -> None:
    ours = obscure.obscure(SECRET_VALUE)
    out = subprocess.run(  # noqa: S603
        [str(_bin("rclone")), "reveal", ours], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == SECRET_VALUE
    theirs = subprocess.run(  # noqa: S603
        [str(_bin("rclone")), "obscure", SECRET_VALUE], capture_output=True, text=True, check=True
    )
    assert obscure.reveal(theirs.stdout.strip()) == SECRET_VALUE


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Env]:
    without_backup_sweep(monkeypatch)
    with central(
        tmp_path, database_url, caplog, c, rclone=_bin("rclone"), restic=_bin("restic")
    ) as e:
        yield e


def test_local_destination_repository_and_maintenance(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = env.work / "nas"
    out = create_destination(env, local_form(target))
    steps = {s["name"]: s for s in out["last_test_result"]["steps"]}
    assert all(s["ok"] for s in steps.values()), steps
    assert out["space_free"] and out["space_total"]
    dest_id = UUID(out["id"])
    sup = env.runtime.destinations
    wait_until(lambda: sup.state(dest_id) == "running", timeout=20)
    proc = sup.processes[dest_id]
    assert oct(proc.socket.stat().st_mode & 0o777) == oct(0o755)

    # A path that is a file fails the test and nothing is saved.
    (env.work / "afile").write_text("x")
    r = env.client.post(
        "/api/v1/destinations",
        json=local_form(env.work / "afile", name="broken"),
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "test_failed"

    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest_id)
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.status_code == 200, r.text
    repo = r.json()["repository"]
    assert r.json()["created"] and repo["status"] == "ready" and repo["repo_version"] == 2
    assert (target / "ferryway" / "repos" / repo["id"] / "config").is_file()
    again = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)}).json()
    assert again["created"] is False and again["repository"]["status"] == "ready"

    async def maintain() -> list[Any]:
        async with repositories.maintenance(env.runtime, UUID(repo["id"])) as m:
            snaps = await m.snapshots()
            await m.unlock()
            await m.check(1)
            await m.prune()
            return snaps

    assert env.call(maintain) == []

    # Supervisor: SIGKILL leaves the socket; the restart removes it and serves again.
    monkeypatch.setattr(supervisor, "BACKOFF_MIN", 0.05)
    pid = proc._proc.pid
    os.kill(pid, signal.SIGKILL)
    wait_until(lambda: proc._proc is not None and proc._proc.pid != pid and proc.up, timeout=20)


# --- the full route: node restic -> Caddy (mutual TLS, forward_auth) -> rclone -------------


@dataclass
class Route:
    port: int
    ca: Path
    work: Path

    def url(self, dest: str, repo: str) -> str:
        return f"rest:https://localhost:{self.port}/repo/{dest}/{repo}/"


def _node_files(node: EnrolledNode, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    pem = directory / f"{node.name}.pem"
    key = node.key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    fd = os.open(pem, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(node.cert_pem + key)
    return pem


@contextlib.contextmanager
def caddy_route(env: Env, host: str = "localhost") -> Iterator[Route]:
    """Agent port app on a real port, and Caddy with the deploy Caddyfile in front of it."""
    runtime = env.runtime

    async def use_local_host() -> None:
        async with runtime.session_factory() as db:
            await settings_store.set_value(db, settings_store.AGENT_HOST, host)
            await db.commit()
        await agent_endpoint.refresh(runtime)

    env.call(use_local_host)
    agent_port = free_port()
    server = _AgentServer(
        __import__("uvicorn").Config(
            env.client.app.state.agent_app,  # type: ignore[attr-defined]
            host="127.0.0.1",
            port=agent_port,
            lifespan="off",
            log_level="warning",
        )
    )
    portal = env.client.portal
    assert portal is not None
    serving = portal.start_task_soon(server.serve)
    wait_until(lambda: server.started, timeout=10)

    pki_dir = env.settings.agent_endpoint_dir
    text = (REPO_ROOT / "deploy" / "central" / "Caddyfile").read_text()
    text = re.sub(r"admin unix//\S+", "admin off", text)
    text = text.replace("/etc/ferryway/agent-endpoint", str(pki_dir))
    text = text.replace("/run/ferryway/rclone", str(env.settings.rclone_socket_dir))
    port = free_port()
    assert ":8443 {" in text
    text = text.replace(":8443 {", f":{port} {{")
    caddy_dir = env.work / "caddy"
    caddy_dir.mkdir()
    conf = caddy_dir / "Caddyfile"
    conf.write_text(text)
    log = (caddy_dir / "caddy.log").open("wb")
    proc = subprocess.Popen(  # noqa: S603
        [str(_bin("caddy")), "run", "--config", str(conf), "--adapter", "caddyfile"],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(caddy_dir),
            "XDG_DATA_HOME": str(caddy_dir / "data"),
            "XDG_CONFIG_HOME": str(caddy_dir / "config"),
            "FERRYWAY_AGENT_UPSTREAM": f"127.0.0.1:{agent_port}",
        },
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:

        def listening() -> bool:
            assert proc.poll() is None, (caddy_dir / "caddy.log").read_text()[-2000:]
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
                return True
            return False

        wait_until(listening, timeout=20)
        yield Route(port, pki_dir / "ca.pem", env.work)
    finally:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(10)
        proc.kill()
        log.close()
        server.should_exit = True
        with contextlib.suppress(Exception):
            serving.result(timeout=10)


def restic(
    route: Route, node_pem: Path, url: str, *args: str, password: str, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [
            str(_bin("restic")),
            "-r",
            url,
            "--cacert",
            str(route.ca),
            "--tls-client-cert",
            str(node_pem),
            "--no-cache",
            *args,
        ],
        env={"PATH": "/usr/bin:/bin", "HOME": str(route.work), "RESTIC_PASSWORD": password},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def raw(
    route: Route,
    node_pem: Path | None,
    method: str,
    path: str,
    body: bytes = b"",
    host: str = "localhost",
) -> int:
    ctx = ssl.create_default_context(cafile=str(route.ca))
    if node_pem is not None:
        ctx.load_cert_chain(str(node_pem))
    conn = http.client.HTTPSConnection(host, route.port, context=ctx, timeout=30)
    try:
        conn.request(method, path, body=body or None)
        return conn.getresponse().status
    finally:
        conn.close()


def test_nodes_may_reach_the_agent_port_by_ip_address(env: Env) -> None:
    """The setup wizard takes an IP address as the "address for agents". TLS clients name no
    server for an IP address, and Caddy answers 421 to that on a port with client certificates
    unless told otherwise: no agent could enrol."""
    node = add_node(env.client, env.agent, env.c, env.admin, "node-a")
    pem = _node_files(node, env.work / "node")
    ip = "127.0.0.1"
    repo = f"/repo/{UUID(int=1)}/{UUID(int=2)}/config"
    body = json.dumps({"token": "x" * 43, "csr_pem": "none"}).encode()
    with caddy_route(env, ip) as route:
        assert raw(route, None, "POST", "/agent/v1/enroll", body, host=ip) == 401
        # The client certificate still decides, as with a name.
        assert raw(route, None, "GET", "/agent/v1/channel", host=ip) == 403
        assert raw(route, None, "GET", repo, host=ip) == 403
        assert raw(route, pem, "GET", "/other", host=ip) == 404
        assert raw(route, pem, "GET", repo, host=ip) == 403  # known node, no operation


def test_route_p8_p9_p3_through_caddy(env: Env) -> None:
    dest = create_destination(env, local_form(env.work / "nas"))["id"]
    wait_until(lambda: env.runtime.destinations.state(UUID(dest)) == "running", timeout=20)
    a = add_node(env.client, env.agent, env.c, env.admin, "node-a")
    b = add_node(env.client, env.agent, env.c, env.admin, "node-b")
    stack_a, stack_b = add_stack(env, a.node_id, "app-a"), add_stack(env, b.node_id, "app-b")
    link_stack(env, stack_a, dest)
    link_stack(env, stack_b, dest)
    repo_a = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_a)}).json()
    repo_b = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_b)}).json()
    ra, rb = UUID(repo_a["repository"]["id"]), UUID(repo_b["repository"]["id"])
    pw_a = env.runtime.keys.repository_password(ra)
    pw_b = env.runtime.keys.repository_password(rb)
    pem_a, pem_b = _node_files(a, env.work / "node"), _node_files(b, env.work / "node")
    data = env.work / "payload"
    data.mkdir()
    (data / "file.bin").write_bytes(os.urandom(3 * 1024 * 1024))

    with caddy_route(env) as route:
        url_a, url_b = route.url(dest, str(ra)), route.url(dest, str(rb))
        # No client certificate: refused before anything else.
        assert raw(route, None, "GET", f"/repo/{dest}/{ra}/config") == 403
        # No operation in progress: no access.
        res = restic(route, pem_a, url_a, "snapshots", password=pw_a)
        assert res.returncode != 0
        op_a, _ = start_operation(env, a.node_id, stack_a, ra)
        res = restic(route, pem_a, url_a, "backup", str(data), "--json", password=pw_a)
        assert res.returncode == 0, res.stderr[-2000:]
        snap = next(
            json.loads(line)["snapshot_id"]
            for line in res.stdout.splitlines()
            if '"message_type":"summary"' in line
        )
        # P8: forget refused, DELETE of a snapshot refused, overwrite of config refused,
        # repository creation refused.
        res = restic(route, pem_a, url_a, "forget", snap, password=pw_a)
        assert res.returncode != 0
        snap_files = list(
            (env.work / "nas" / "ferryway" / "repos" / str(ra) / "snapshots").iterdir()
        )
        assert len(snap_files) == 1
        name = snap_files[0].name
        assert raw(route, pem_a, "DELETE", f"/repo/{dest}/{ra}/snapshots/{name}") == 403
        assert raw(route, pem_a, "POST", f"/repo/{dest}/{ra}/config", b"x") == 403
        assert raw(route, pem_a, "POST", f"/repo/{dest}/{ra}/?create=true") == 403
        # Overwriting an existing file: allowed by the permission endpoint (a POST of a named
        # file), refused by append-only rclone (second layer).
        data_dir = env.work / "nas" / "ferryway" / "repos" / str(ra) / "data"
        existing = next(p.name for p in data_dir.rglob("*") if p.is_file())
        status = raw(route, pem_a, "POST", f"/repo/{dest}/{ra}/data/{existing}", b"overwrite")
        assert status == 403, status  # rclone refuses (D2); the file is unchanged
        content = next(p for p in data_dir.rglob(existing)).read_bytes()
        assert content != b"overwrite"
        # Path tricks.
        # Path tricks: refused by the endpoint (it judges the raw URI), or not routed at all
        # (404: Caddy's cleaned path no longer matches the data route).
        assert raw(route, pem_a, "GET", f"/repo/{dest}/{ra}/../{rb}/config") == 403
        assert raw(route, pem_a, "GET", f"/repo/{dest}/{rb}/data/../../{ra}/config") == 403
        assert raw(route, pem_a, "GET", f"/repo/{dest}/{ra}/%2e%2e/config") in (403, 404)
        assert raw(route, pem_a, "GET", f"/repo/{dest}/{ra}/config?x=1") == 403
        # P9: node B (even with its own operation) never reaches A's repository, nor A B's.
        start_operation(env, b.node_id, stack_b, rb)
        assert restic(route, pem_b, url_a, "snapshots", password=pw_a).returncode != 0
        assert restic(route, pem_a, url_b, "snapshots", password=pw_b).returncode != 0
        assert restic(route, pem_b, url_b, "snapshots", password=pw_b).returncode == 0
        # The operation ends: no more access.
        env.call(finish, env.runtime, op_a, OperationStatus.SUCCEEDED)
        assert restic(route, pem_a, url_a, "snapshots", password=pw_a).returncode != 0

        # Restore grant: read-only; restic needs --no-lock.
        op_read, _ = start_operation(env, a.node_id, stack_a, ra, GrantMode.READ)
        out_dir = env.work / "restored"
        res = restic(
            route,
            pem_a,
            url_a,
            "--no-lock",
            "restore",
            snap,
            "--target",
            str(out_dir),
            password=pw_a,
        )
        assert res.returncode == 0, res.stderr[-2000:]
        restored = next(out_dir.rglob("file.bin"))
        assert (
            hashlib.sha256(restored.read_bytes()).digest()
            == hashlib.sha256((data / "file.bin").read_bytes()).digest()
        )
        assert (
            restic(
                route, pem_a, url_a, "restore", snap, "--target", str(out_dir), password=pw_a
            ).returncode
            != 0
        )
        assert restic(route, pem_a, url_a, "backup", str(data), password=pw_a).returncode != 0

        # P3: revoke node A through the API: its next request is refused.
        op_last, _ = start_operation(env, a.node_id, stack_a, ra)
        assert raw(route, pem_a, "GET", f"/repo/{dest}/{ra}/config") == 200
        r = env.client.post(
            f"/api/v1/nodes/{a.node_id}/revoke",
            json={"name": "node-a"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
        assert raw(route, pem_a, "GET", f"/repo/{dest}/{ra}/config") == 403

    # The central's view: one snapshot, written by the node through the append-only route.
    async def central_snapshots() -> list[Any]:
        async with repositories.maintenance(env.runtime, ra) as m:
            snaps = await m.snapshots()
            await m.forget([snaps[0]["id"]])
            return snaps

    # A's restore and last backup are still in progress (revocation ends grants, not
    # operations): maintenance waits until they are closed, then runs. Node B's grant is still
    # in force on its own repository, not on A's.
    async def busy() -> str:
        try:
            async with repositories.maintenance(env.runtime, ra):
                return "ran"
        except DestinationError as err:
            return err.code

    assert env.call(busy) == "repository_busy"
    for op in (op_read, op_last):
        env.call(finish, env.runtime, op, OperationStatus.FAILED)
    snaps = env.call(central_snapshots)
    assert [s["short_id"] for s in snaps] == [snap[:8]]


# --- SFTP against a real server (linuxserver/openssh-server, started by ./dev py-test-data) --

SFTP_HOST = os.environ.get("FERRYWAY_TEST_SFTP_HOST")
SFTP_PASSWORD = os.environ.get("FERRYWAY_TEST_SFTP_PASSWORD", "")
SFTP_KEYS = [k for k in os.environ.get("FERRYWAY_TEST_SFTP_KEYS", "").split(",") if k]


@pytest.mark.skipif(not SFTP_HOST, reason="needs the SFTP server of ./dev py-test-data")
def test_sftp_destination(env: Env) -> None:
    from tests import fake_tools

    def wait_ssh() -> bool:
        with contextlib.suppress(OSError), socket.create_connection((SFTP_HOST, 2222), 0.5):
            return True
        return False

    wait_until(wait_ssh, timeout=30)
    form: dict[str, Any] = {
        "kind": "sftp",
        "root": "ferryway",
        "params": {"host": SFTP_HOST, "port": 2222, "user": "fwtest"},
        "secrets": {"password": SFTP_PASSWORD},
    }
    body: dict[str, Any] = {}

    def tested() -> bool:
        nonlocal body
        body = env.client.post("/api/v1/destinations/test", json=form).json()
        return bool(body.get("ok"))

    wait_until(tested, timeout=30)  # sshd may still be starting
    assert body["host_key"] in SFTP_KEYS, body
    assert body["host_key_fingerprint"].startswith("SHA256:")
    steps = {s["name"]: s for s in body["steps"]}
    assert steps["free_space"]["ok"] and body["space"]["free"] > 0  # about works with shell none
    # A wrong password: refused, and never echoed.
    bad = {**form, "secrets": {"password": fake_tools.WRONG_PASSWORD}}
    r = env.client.post("/api/v1/destinations/test", json=bad)
    assert r.json()["ok"] is False and fake_tools.WRONG_PASSWORD not in r.text
    # Another pinned key: refused.
    wrong_key = {**form, "params": {**form["params"], "host_keys": fake_tools.HOST_KEY}}
    r = env.client.post("/api/v1/destinations/test", json=wrong_key)
    assert r.json()["ok"] is False
    assert "mismatch" in json.dumps(r.json()["steps"]).lower()
    # Saved with the confirmed key; then a repository on it, created by the central.
    form["params"]["host_keys"] = body["host_key"]
    out = create_destination(env, {**form, "name": "sftp-example"})
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, out["id"])
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.status_code == 200 and r.json()["repository"]["status"] == "ready", r.text
    wait_until(lambda: env.runtime.destinations.state(UUID(out["id"])) == "running", timeout=20)

    # Key authentication: install a public key with the password, then sign in with the key
    # (rclone key_pem given as one line with "\\n", per rclone's sftp help).
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = ed25519.Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    rc = subprocess.run(  # noqa: S603
        [str(_bin("rclone")), "--config", "", "rcat", "DEST:.ssh/authorized_keys"],
        input=public + b"\n",
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(env.work),
            "RCLONE_CONFIG_DEST_TYPE": "sftp",
            "RCLONE_CONFIG_DEST_HOST": SFTP_HOST or "",
            "RCLONE_CONFIG_DEST_PORT": "2222",
            "RCLONE_CONFIG_DEST_USER": "fwtest",
            "RCLONE_CONFIG_DEST_PASS": obscure.obscure(SFTP_PASSWORD),
            "RCLONE_CONFIG_DEST_HOST_KEYS": body["host_key"],
            "RCLONE_CONFIG_DEST_SHELL_TYPE": "none",
        },
        capture_output=True,
        check=False,
    )
    assert rc.returncode == 0, rc.stderr[-500:]
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    by_key = {**form, "secrets": {"private_key": pem}}
    r = env.client.post("/api/v1/destinations/test", json=by_key)
    assert r.json()["ok"] is True, r.json()
