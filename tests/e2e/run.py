"""End-to-end tests of stages 3, 4 and 6 (``./dev e2e`` and ``./dev e2e-ui``).

Runs inside the runner container (``tests/e2e/Dockerfile``) with the Docker socket and the
repository mounted at its host path. Modes:

- ``api``: setup through the API, enrolment of real agent containers with the command the
  central shows, token reuse, revocation, certificate renewal, proxy restart; then stage 4
  (``stage4.py``): inventory, definitions and drift, Portainer instance, environment matching,
  agent installation through Portainer, Portainer stack definition, leak checks; then the
  backup (``backup.py``): acceptance tests P3 (data part), P4 (manual part), P5 to P9; the
  rounds (``rounds.py``): P4 (scheduled part), P10, P11; the restore (``restore.py``): P12,
  P13; the migration (``migration.py``): the phase 2 proofs M1 to M8; the backup of
  Portainer's configuration (``portainer_backup.py``): PC1 to PC4; the recovery
  (``recovery.py``): P15, P16, P17 stores. ``FW_E2E_PART=stage4`` skips the stage 3 checks,
  ``FW_E2E_PART=backup`` stages 3 and 4, ``rounds``, ``restore``, ``migration``,
  ``routes``, ``portainer-backup`` and ``recovery`` also run only that part
  of the backup test (development only).
  ``FW_E2E_PART=portainer`` runs the Portainer parts only: stage 4 without the stage 3 checks,
  then the backup setup and the restore (P1 through Portainer, P13 with and without it); with
  ``FW_PORTAINER_VERSION`` it checks one supported Portainer line (``fwportainer.py``).
- ``ui``: the same stack with the stage 4 fixtures and a Portainer server, then the Playwright
  test in ``web/e2e`` drives the browser.

The stack is always torn down, also on failure (``./dev`` cleans leftovers as a safety net).
"""

import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import agentupdate
import backup
import remote
import stage4
import upgrade
from fwe2e import (
    ADMIN_USER,
    AGENT_HOST,
    AGENT_PORT,
    ROOT,
    Api,
    E2EError,
    Stack,
    Totp,
    env,
    log,
    new_password,
    sh,
    wait_for,
)

APP_URL = "http://central.example.test:8080"
STEP_UP = "X-Ferryway-Totp"
# FW_E2E_PART values that skip stages 3 and 4
BACKUP_PARTS = (
    "backup",
    "rounds",
    "restore",
    "restore-test",
    "second-destination",
    "migration",
    "routes",
    "portainer-backup",
    "recovery",
)


def complete_setup(api: Api, code: str, password: str, secrets: list[str]) -> tuple[Totp, str, str]:
    """The setup wizard through the API; returns the admin's TOTP, the CA fingerprint and the
    master key (the backup test derives repository passwords from it, like the offline
    recovery). One-time secrets shown on the way are added to ``secrets`` (checked against the
    logs)."""
    h = {"X-Setup-Code": code}
    status = api.call("GET", "/setup/status")
    assert status["mode"] == "setup", status
    admin = api.call("POST", "/setup/admin", {"username": ADMIN_USER, "password": password}, h)
    totp = Totp(admin["secret"])
    secrets.append(admin["secret"])
    codes = api.call("POST", "/setup/admin/totp", {"code": totp.next_code()}, h)
    assert len(codes["recovery_codes"]) == 10
    secrets += codes["recovery_codes"]
    key = api.call("POST", "/setup/master-key", None, h)
    secrets.append(key["master_key"])
    groups = key["master_key"].split("-")
    api.call(
        "POST",
        "/setup/master-key/confirm",
        {"groups": {str(i): groups[i - 1] for i in key["confirm_groups"]}},
        h,
    )
    api.call(
        "POST",
        "/setup/globals",
        {"agent_host": AGENT_HOST, "agent_port": AGENT_PORT, "timezone": "UTC", "language": "en"},
        h,
    )
    done = api.call("POST", "/setup/finish", None, h)
    assert done["mode"] == "ready"
    log("setup completed through the API")
    return totp, done["ca_fingerprint"], key["master_key"]


def login(api: Api, password: str, totp: Totp) -> None:
    started = api.call("POST", "/auth/login", {"username": ADMIN_USER, "password": password})
    challenge = {"challenge_id": started["challenge_id"], "code": totp.next_code()}
    api.call("POST", "/auth/mfa", challenge)
    me = api.call("GET", "/auth/me")
    assert me["username"] == ADMIN_USER, me
    log("signed in with password + TOTP")


def node_by_name(api: Api, name: str) -> dict[str, Any] | None:
    return next((n for n in api.call("GET", "/nodes") if n["name"] == name), None)


def wait_connected(api: Api, name: str, timeout: float = 60) -> dict[str, Any]:
    def probe() -> dict[str, Any] | None:
        node = node_by_name(api, name)
        return node if node and node["connected"] and node["reachable"] else None

    return wait_for(f"node {name} connected", probe, timeout)


def heartbeat_seen(api: Api, name: str) -> Callable[[], dict[str, Any] | None]:
    """Probe: the node, once a heartbeat has filled in its Docker state."""

    def probe() -> dict[str, Any] | None:
        node = node_by_name(api, name)
        return node if node and node["docker_reachable"] is not None else None

    return probe


def enrol(stack: Stack, api: Api, totp: Totp, name: str, label: str) -> tuple[dict[str, Any], str]:
    out = api.call("POST", "/nodes/enrollment", {"name": name}, {STEP_UP: totp.next_code()})
    assert out["token"] in out["command"]
    assert out["agent_url"] == f"https://{AGENT_HOST}:{AGENT_PORT}", out["agent_url"]
    container = stack.run_agent(out["command"], label)
    return out, container


REFUSED = "the central refused this node"
FORGED_IP = "198.51.100.77"


def container_file(container: str, path: str, docker: tuple[str, ...] = ("docker",)) -> str:
    """A file of a container, copied out with ``docker cp`` (the agent image has no shell)."""
    with tempfile.TemporaryDirectory() as tmp:
        sh(*docker, "cp", f"{container}:{path}", tmp)
        return (Path(tmp) / Path(path).name).read_text()


def state_file(stack: Stack, container: str, name: str) -> str:
    """A file of the agent's state volume (agents run in the node engine)."""
    return container_file(container, f"/state/{name}", ("docker", "-H", stack.node.host))


def request(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes = b"",
    tls: ssl.SSLContext | None = None,
) -> int:
    """Status of one HTTP/1.1 request (TLS when ``tls`` is given)."""
    if tls is not None:
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, context=tls, timeout=10
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request(method, path, body=body or None, headers=headers)
        return conn.getresponse().status
    finally:
        conn.close()


WS_UPGRADE = {
    "Connection": "Upgrade",
    "Upgrade": "websocket",
    "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": "MDEyMzQ1Njc4OWFiY2RlZg==",  # 16 bytes, RFC 6455 section 4.1
}


def check_agent_port_security(stack: Stack, api: Api, agent: str) -> None:
    """The proxy and the internal port refuse forged identities (finding of the stage 3
    review): no client certificate with forged identity headers, /repo, direct requests to the
    app's internal port from another container, and a forged client address at enrolment."""
    cert_pem = state_file(stack, agent, "cert.pem")
    ca_pem = state_file(stack, agent, "ca.pem")
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()
    tls = ssl.create_default_context(cadata=ca_pem)
    forged = {
        "X-Ferryway-Client-Verified": "1",
        "X-Ferryway-Client-Fingerprint": fingerprint,
        "X-Ferryway-Client-Serial": "1",
        "X-Ferryway-Client-Ip": FORGED_IP,
        "X-Ferryway-Proxy-Auth": "forged-" + "x" * 40,
    }
    # 1. Through the proxy without a client certificate: the channel and /repo are refused.
    status = request(
        AGENT_HOST, AGENT_PORT, "GET", "/agent/v1/channel", {**WS_UPGRADE, **forged}, tls=tls
    )
    assert status == 403, f"channel without a client certificate answered {status}"
    status = request(AGENT_HOST, AGENT_PORT, "GET", "/repo/x", forged, tls=tls)
    assert status == 403, f"/repo answered {status}"
    # 2. Straight to the app's internal port from another container (the runner shares the
    # app's general network): refused without the proxy secret, identity headers or not.
    status = request("app", 8081, "GET", "/agent/v1/channel", {**WS_UPGRADE, **forged})
    assert status == 403, f"direct channel request answered {status}"
    status = request("app", 8081, "POST", "/agent/v1/enroll", forged, b"{}")
    assert status == 403, f"direct enrolment request answered {status}"
    try:
        socket.getaddrinfo("app-agent-endpoint", 8081)
    except socket.gaierror:
        pass
    else:
        raise E2EError("the agent-endpoint network alias resolves outside that network")
    # 3. A forged client address at enrolment is replaced by the real peer address.
    body = json.dumps({"token": "e2e-" + "x" * 40, "csr_pem": "none"}).encode()
    headers = {"Content-Type": "application/json", "X-Ferryway-Client-Ip": FORGED_IP}
    status = request(AGENT_HOST, AGENT_PORT, "POST", "/agent/v1/enroll", headers, body, tls=tls)
    assert status == 401, f"enrolment with an unknown token answered {status}"
    latest = api.call("GET", "/audit?action=node.enroll&outcome=failure&limit=1")["items"][0]
    assert latest["ip"] and latest["ip"] != FORGED_IP, latest["ip"]
    log("agent port: forged identity headers and direct internal requests refused")


def since_start(stack: Stack, container: str) -> str:
    """Log of the last start of an agent container."""
    return stack.agent_logs(container).rsplit("ferryway agent starting", 1)[-1]


def test_api(stack: Stack) -> None:
    api = Api(APP_URL)
    password = new_password()
    secrets = [password]
    totp, ca_fingerprint, master_key = complete_setup(api, stack.setup_code(), password, secrets)
    login(api, password, totp)
    part = os.environ.get("FW_E2E_PART", "")
    if part in ("stage4", "portainer"):
        enrolment, _agent = enrol(stack, api, totp, "node-example-b", "agent-b")
        secrets.append(enrolment["token"])
        node_b = wait_for("the heartbeat", heartbeat_seen(api, "node-example-b"), 60)
    elif part not in BACKUP_PARTS:
        node_b = test_stage3(stack, api, totp, ca_fingerprint, secrets)
    if part not in BACKUP_PARTS:
        t0 = time.monotonic()
        stage4.test_stage4(stack, api, totp, node_b, secrets)
        log(f"stage 4 checks took {time.monotonic() - t0:.0f}s")
    t0 = time.monotonic()
    backup.test_backup(stack, api, totp, master_key, lambda: login(api, password, totp), secrets)
    log(f"backup checks took {time.monotonic() - t0:.0f}s")


def start(stack: Stack) -> backup.Ctx:
    api = Api(APP_URL)
    password = new_password()
    secrets = [password]
    totp, _fingerprint, master_key = complete_setup(api, stack.setup_code(), password, secrets)
    login(api, password, totp)
    return backup.Ctx(stack, api, totp, master_key, lambda: login(api, password, totp), secrets)


def test_stage3(
    stack: Stack, api: Api, totp: Totp, ca_fingerprint: str, secrets: list[str]
) -> dict[str, Any]:
    """Stage 3 checks; returns node-example-b, still connected (used by stage 4)."""

    # 1. Enrolment with the shown command -> connected.
    enrolment, agent_a = enrol(stack, api, totp, "node-example-a", "agent-a")
    assert enrolment["ca_fingerprint"] == ca_fingerprint
    wait_connected(api, "node-example-a")
    # Connected is set at Welcome; the Docker fields come with the first heartbeat, just after.
    node_a = wait_for("node-example-a's first heartbeat", heartbeat_seen(api, "node-example-a"), 30)
    assert node_a["status"] == "active" and node_a["certificate"]["status"] == "active", node_a
    assert node_a["agent_version"] and node_a["docker_version"], node_a
    assert node_a["protocol_version"] == 1 and not node_a["agent_outdated"], node_a
    assert node_a["docker_reachable"] is True, node_a
    log(f"node-example-a connected (docker {node_a['docker_version']})")
    check_agent_port_security(stack, api, agent_a)

    # 2. The same token again (second agent, own state) -> refused, no second node.
    reuse = stack.run_agent(enrolment["command"], "agent-reuse")
    wait_for(
        "the reused token to be rejected",
        lambda: "rejected the enrolment token" in stack.agent_logs(reuse),
        60,
    )
    names = [n["name"] for n in api.call("GET", "/nodes")]
    assert names == ["node-example-a"], names
    failures = api.call("GET", "/audit?action=node.enroll&outcome=failure")
    assert failures["total"] >= 2, failures
    log("reused token refused (agent idle, enrolment failure audited)")
    stack.remove_agent(reuse)

    # 3. Revocation closes the live channel within 2 s; reconnections are refused.
    code = totp.next_code()
    t0 = time.monotonic()
    api.call("POST", f"/nodes/{node_a['id']}/revoke", {"name": "node-example-a"}, {STEP_UP: code})
    answered = time.monotonic() - t0
    # Waits past the 2 s budget only to say where the time went when it is missed.
    wait_for(
        "the agent to see the revocation",
        lambda: REFUSED in since_start(stack, agent_a),
        max(2 - answered, 0) + 5,
        every=0.1,
    )
    took = time.monotonic() - t0
    assert took <= 2, (
        f"revocation reached the agent after {took:.2f}s: the revoke request took "
        f"{answered:.2f}s, the agent saw the refusal {took - answered:.2f}s after its answer"
    )
    log(f"revocation reached the agent {took:.2f}s after the request")
    node = node_by_name(api, "node-example-a")
    assert node and node["status"] == "revoked" and not node["connected"], node
    stack.node.docker("restart", "-t", "5", agent_a)
    wait_for(
        "the restarted revoked agent to be refused",
        lambda: '"reason":"REFUSED_REASON_REVOKED"' in since_start(stack, agent_a),
        60,
    )
    node = node_by_name(api, "node-example-a")
    assert node and not node["connected"], node
    log("revoked agent refused after a restart")

    # 4. Short certificate lifetime -> renewal at two thirds of it, node stays connected.
    api.call(
        "PATCH", "/settings/nodes", {"cert_lifetime_seconds": 120}, {STEP_UP: totp.next_code()}
    )
    enrolment_b, agent_b = enrol(stack, api, totp, "node-example-b", "agent-b")
    node_b = wait_connected(api, "node-example-b")
    connected_at = time.monotonic()
    first = node_b["certificate"]
    log("node-example-b connected with a 120 s certificate; waiting for the renewal (~80 s)")
    node_b = wait_for("the certificate renewal", renewed_from(api, first["serial"]), 150, every=1)
    elapsed = time.monotonic() - connected_at
    # Two thirds of 120 s (plus the short back-dating) is about 76 s after issuance.
    assert elapsed > 55, f"renewed {elapsed:.0f}s after connecting: too early"
    second = node_b["certificate"]
    assert second["status"] == "active", node_b
    wait_connected(api, "node-example-b", 30)
    log(f"certificate renewed {elapsed:.0f}s after connecting, node connected")

    # 5. Proxy restart once the first certificate has expired: the agent reconnects, so it
    # uses the renewed certificate.
    first_end = datetime.fromisoformat(first["not_after"])
    time.sleep(max(0.0, (first_end - datetime.now(UTC)).total_seconds() + 2))
    stack.compose("stop", "-t", "5", "caddy")
    wait_for(
        "node-example-b disconnected",
        lambda: not (node_by_name(api, "node-example-b") or {}).get("connected", True),
        15,
    )
    stack.compose("start", "caddy")
    wait_connected(api, "node-example-b", 90)
    log("agent reconnected after the proxy restart, with the renewed certificate")

    # The renewed certificate is renewed in turn before it ends.
    wait_for("the second renewal", renewed_from(api, second["serial"]), 150, every=1)
    wait_connected(api, "node-example-b", 30)
    renewals = api.call("GET", "/audit?action=node.certificate_renew")
    assert renewals["total"] >= 2, renewals
    log("second renewal done, node connected")

    # One-time secrets never reach a log (the setup code is printed by design).
    secrets += [enrolment["token"], enrolment_b["token"]]
    proxy_secret = container_file(stack.container("app"), "/data/pki/agent-endpoint/proxy.secret")
    assert len(proxy_secret.strip()) >= 43
    secrets.append(proxy_secret.strip())
    texts = {name: stack.logs(name) for name in (stack.container("app"), stack.container("caddy"))}
    texts |= {name: stack.agent_logs(name) for name in (agent_a, agent_b)}
    for secret in secrets:
        for name, text in texts.items():
            if secret in text:
                raise E2EError(f"a secret appears in the log of {name}")

    # Stage 4 goes on with node-example-b: certificates of the normal lifetime again, and the
    # revoked agent removed.
    api.call(
        "PATCH",
        "/settings/nodes",
        {"cert_lifetime_seconds": 90 * 86400},
        {STEP_UP: totp.next_code()},
    )
    stack.remove_agent(agent_a)
    # node-example-b still holds a 120 s certificate: wait for its renewal (a 90-day one now)
    # here, or it falls in stage 4 and the reconnect it causes abandons a running operation.
    current = (node_by_name(api, "node-example-b") or {})["certificate"]
    if datetime.fromisoformat(current["not_after"]) - datetime.now(UTC) < timedelta(days=1):
        probe = renewed_from(api, current["serial"])
        wait_for("the renewal to a 90-day certificate", probe, 150, every=1)
    node = wait_connected(api, "node-example-b", 30)
    end = datetime.fromisoformat(node["certificate"]["not_after"])
    assert end - datetime.now(UTC) > timedelta(days=80), node["certificate"]
    return node


def renewed_from(api: Api, serial: str) -> Callable[[], dict[str, Any] | None]:
    def probe() -> dict[str, Any] | None:
        node = node_by_name(api, "node-example-b")
        cert = node and node["certificate"]
        return node if cert and cert["serial"] != serial else None

    return probe


def test_ui(stack: Stack) -> None:
    code = stack.setup_code()
    planted = stage4.Planted()
    stage4.deploy_fixtures(stack.node, stack.project, planted)
    portainer = stage4.Portainer(stack.node)
    stage4.ensure_images(portainer.image)
    portainer.start()
    portainer.add_local_environment("fw-e2e-local")
    cmd = ["npx", "--no-install", "playwright", "test", "--config", "e2e/playwright.config.ts"]
    environment = {
        **os.environ,
        "FW_BASE_URL": APP_URL,
        "FW_SETUP_CODE": code,
        "FW_PROJECT": stack.project,
        "FW_NETWORK": stack.network,
        "FW_AGENT_HOST": AGENT_HOST,
        "FW_AGENT_PORT": str(AGENT_PORT),
        "FW_APP_SECRET": planted.dotenv,
        "FW_PORTAINER_URL": portainer.url,
        "FW_PORTAINER_KEY": portainer.api_key,
        "FW_PORTAINER_VERSION": portainer.version,
    }
    log("running the Playwright test")
    result = subprocess.run(cmd, cwd=ROOT / "web", env=environment, check=False)  # noqa: S603
    if result.returncode != 0:
        raise E2EError(f"Playwright test failed ({result.returncode})")
    values = [*planted.values(), portainer.api_key, portainer.password]
    for name in (stack.container("app"), stack.container("caddy")):
        stage4.check_no_leak(f"the log of {name}", stack.logs(name), values)
    log("no planted secret in the central and proxy logs")


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "api"
    stack = Stack(project=env("FW_PROJECT"), runner=os.environ.get("FW_RUNNER"))
    ok = False
    new = upgrade.old_version() if mode == "upgrade" else ("", "")
    try:
        stack.up()
        if mode == "api":
            test_api(stack)
        elif mode == "ui":
            test_ui(stack)
        elif mode == "upgrade":
            upgrade.test_upgrade(start(stack), *new)
        elif mode == "agent-update":
            agentupdate.test_agent_update(start(stack), env("FW_AGENT_IMAGE"))
        elif mode == "remote":
            remote.test_remote(start(stack))
        else:
            raise SystemExit(f"unknown mode {mode}")
        ok = True
    except Exception as err:
        log(f"FAILED: {err}")
        if not isinstance(err, E2EError):
            traceback.print_exc()
        stack.dump_logs()
    finally:
        stack.report_central()
        stack.down()
    log("PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
