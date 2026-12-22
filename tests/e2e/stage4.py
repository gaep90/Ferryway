"""End-to-end checks of stage 4: inventory, stack definitions, Portainer (``./dev e2e``), and
the fixtures shared with the browser test (``./dev e2e-ui``).

Fixtures, deployed in a node engine (:class:`fwe2e.Engine`) with invented values:

- a Compose project (``fw-e2e-app``) started with Compose 5.8.0 (the version in the agent
  image, so the config hashes compare, stage 4 design K2/K13) from files on the node's host:
  a ``.env``, an ``env_file``, an inline secret, a ``--password=`` argument, a relative bind
  folder, a named volume, the Docker socket (a system path) and a ``db`` service;
- a standalone ``docker run`` container (``fw-e2e-single``) with a volume, a bind folder and a
  secret in its environment (owner decision of 10 Dec: standalone containers are backup units
  of their own, kind ``container``);
- a created container using a CIFS volume whose options hold a password (never started).

Every planted secret is checked against every API answer (except the clear view, which needs
step-up), the logs of the central, the proxy and the agents, and the central's database file.
"""

import functools
import importlib.util
import itertools
import secrets
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fwe2e import (
    BUSYBOX_IMAGE,
    ROOT,
    Api,
    E2EError,
    Engine,
    Stack,
    Totp,
    ensure_images,
    env,
    log,
    new_password,
    sh,
    wait_for,
)
from fwportainer import Portainer, start_agent

STEP_UP = "X-Ferryway-Totp"
APP = "fw-e2e-app"
APP_DIR = "/srv/fw-e2e/app"
SINGLE = "fw-e2e-single"
SINGLE_DIR = "/srv/fw-e2e/single"
CIFS_USER = "fw-e2e-cifs-user"
PSTACK = "fw-e2e-pstack"
INSTANCE = "portainer-example"
REGISTRY_IMAGE = "registry:3.0.0"
AGENT_REF = "localhost:5000/ferryway-agent:e2e"  # registry inside the second node engine


@dataclass
class Planted:
    """Invented secrets, new per run."""

    dotenv: str = field(default_factory=lambda: "e2e-dotenv-" + secrets.token_hex(12))
    dotenv_changed: str = field(default_factory=lambda: "e2e-dotenv2-" + secrets.token_hex(12))
    env_file: str = field(default_factory=lambda: "e2e-envfile-" + secrets.token_hex(12))
    inline: str = field(default_factory=lambda: "e2e-inline-" + secrets.token_hex(12))
    argument: str = field(default_factory=lambda: "e2e-argument-" + secrets.token_hex(12))
    single: str = field(default_factory=lambda: "e2e-single-" + secrets.token_hex(12))
    cifs: str = field(default_factory=lambda: "e2e-cifs-" + secrets.token_hex(12))
    portainer_env: str = field(default_factory=lambda: "e2e-pstack-" + secrets.token_hex(12))
    exec_arg: str = field(default_factory=lambda: "e2e-execarg-" + secrets.token_hex(12))
    label: str = field(default_factory=lambda: "e2e-label-" + secrets.token_hex(12))
    url_token: str = field(default_factory=lambda: "e2e-urltoken-" + secrets.token_hex(12))
    others: list[str] = field(default_factory=list)  # the Portainer API key and password

    def values(self) -> list[str]:
        return [
            *self.others,
            self.dotenv,
            self.dotenv_changed,
            self.env_file,
            self.inline,
            self.argument,
            self.single,
            self.cifs,
            self.portainer_env,
            self.exec_arg,
            self.label,
            self.url_token,
        ]


def compose_file(planted: Planted, db_sleep: str = "86400") -> str:
    return f"""# Ferryway end-to-end fixture (invented values).
name: {APP}
services:
  web:
    image: {BUSYBOX_IMAGE}
    command: ["sh", "-c", "sleep 86400", "--password={planted.argument}",
              "--password", "{planted.exec_arg}"]
    labels: ["example.auth.password={planted.label}",
             "example.source=https://{planted.url_token}@git.example.test/team/web.git"]
    environment:
      APP_SECRET: ${{APP_SECRET}}
      DB_PASSWORD: {planted.inline}
    env_file: [./app.env]
    volumes:
      - ./data:/data
      - appdata:/var/lib/app
      - /var/run/docker.sock:/var/run/docker.sock:ro
    depends_on: [db]
  db:
    image: {BUSYBOX_IMAGE}
    command: ["sleep", "{db_sleep}"]
volumes:
  appdata:
"""


def install_compose(engine: Engine, project: str) -> None:
    """Compose 5.8.0 on the node's host: the standalone binary copied out of the agent image
    (``deploy/agent/Dockerfile``)."""
    src = f"{project}-compose-src"
    sh("docker", "create", "--name", src, "--label", f"fw-e2e={project}", env("FW_AGENT_IMAGE"))
    try:
        out = subprocess.Popen(  # noqa: S603
            ["docker", "cp", f"{src}:/usr/local/bin/docker-compose", "-"],  # noqa: S607
            stdout=subprocess.PIPE,
        )
        assert out.stdout is not None
        put = subprocess.run(  # noqa: S603
            ["docker", "cp", "-", f"{engine.name}:/usr/local/bin/"],  # noqa: S607
            stdin=out.stdout,
            capture_output=True,
            check=False,
        )
        out.stdout.close()
        if out.wait() != 0 or put.returncode != 0:
            raise E2EError("could not copy the Compose binary into the node engine")
    finally:
        sh("docker", "rm", "-f", src, check=False)


def compose_up(engine: Engine) -> None:
    engine.exec("sh", "-c", f"cd {APP_DIR} && /usr/local/bin/docker-compose up -d --quiet-pull")


def deploy_fixtures(engine: Engine, project: str, planted: Planted) -> None:
    log(f"deploying the stage 4 fixtures in {engine.label}")
    install_compose(engine, project)
    engine.write_file(f"{APP_DIR}/compose.yaml", compose_file(planted))
    engine.write_file(f"{APP_DIR}/.env", f"APP_SECRET={planted.dotenv}\n")
    engine.write_file(f"{APP_DIR}/app.env", f"APP_TOKEN={planted.env_file}\n")
    engine.write_file(f"{APP_DIR}/data/readme.txt", "bind folder of the end-to-end fixture\n")
    engine.exec("chmod", "0600", f"{APP_DIR}/.env")
    compose_up(engine)
    engine.write_file(f"{SINGLE_DIR}/settings.conf", "standalone fixture\n")
    engine.docker(
        "run", "-d", "--name", SINGLE, "--restart", "unless-stopped",
        "-e", f"SINGLE_TOKEN={planted.single}", "-v", "fw-e2e-single-data:/data",
        "-v", f"{SINGLE_DIR}:/config", BUSYBOX_IMAGE, "sleep", "86400",
    )  # fmt: skip
    engine.docker(
        "volume", "create", "--driver", "local", "--opt", "type=cifs",
        "--opt", "device=//192.0.2.10/share",
        "--opt", f"o=username=e2e,password={planted.cifs}", "fw-e2e-cifs",
    )  # fmt: skip
    engine.docker("create", "--name", CIFS_USER, "-v", "fw-e2e-cifs:/mnt", BUSYBOX_IMAGE, "true")


# --- API helpers ------------------------------------------------------------------------------


def wait_operation(api: Api, op_id: str, timeout: float = 150) -> dict[str, Any]:
    def probe() -> dict[str, Any] | None:
        op = api.call("GET", f"/operations/{op_id}")
        return op if op["status"] not in ("pending", "sent", "running") else None

    op = wait_for(f"operation {op_id}", probe, timeout, every=1)
    if op["status"] != "succeeded":
        raise E2EError(f"operation {op['type']} ended {op['status']}: {op['detail']}")
    return op


def run_inventory(api: Api, node_id: str) -> dict[str, dict[str, Any]]:
    op = api.call("POST", f"/nodes/{node_id}/inventory", expect=202)
    wait_operation(api, op["operation_id"])
    stacks = api.call("GET", f"/stacks?node_id={node_id}")
    return {s["key"]: s for s in stacks}


def detail(api: Api, stack_id: str) -> dict[str, Any]:
    out: dict[str, Any] = api.call("GET", f"/stacks/{stack_id}")
    return out


class Components(dict[tuple[str, str], dict[str, Any]]):
    def __missing__(self, key: tuple[str, str]) -> dict[str, Any]:
        raise E2EError(f"component {key} not found; present: {sorted(self)}")


def components(stack: dict[str, Any]) -> Components:
    """Components by (kind, key); bind keys are cleaned paths, ``/var/run`` read as ``/run``."""
    return Components({(c["kind"], c["key"]): c for c in stack["components"]})


def read_definition(api: Api, stack_id: str) -> dict[str, Any]:
    op = api.call("POST", f"/stacks/{stack_id}/definition/read", expect=202)
    wait_operation(api, op["operation_id"])
    return detail(api, stack_id)


def versions(api: Api, stack_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = api.call("GET", f"/stacks/{stack_id}/definitions")
    return out


def view(api: Api, stack_id: str, version: int) -> dict[str, str]:
    out = api.call("GET", f"/stacks/{stack_id}/definitions/{version}")
    assert out["masked"] is True, out
    return {p["name"]: p["content"] for p in out["parts"]}


def wait_read_done(api: Api, stack_id: str) -> dict[str, Any]:
    """The stack once a definition read has finished (the central requests one by itself for
    a new stack)."""
    return wait_for(
        "the first definition read",
        lambda: (s := detail(api, stack_id))["definition_read_at"] and s,
        150,
        every=1,
    )


def _load_forms() -> Callable[[str], list[tuple[str, str]]]:
    """``forms`` of the central's secrets suite: one list of forms for both."""
    path = ROOT / "central/tests/leak_forms.py"
    spec = importlib.util.spec_from_file_location("leak_forms", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    found: Callable[[str], list[tuple[str, str]]] = module.forms
    return found


_forms = _load_forms()


@functools.lru_cache(maxsize=4096)
def leak_forms(value: str) -> tuple[tuple[str, bytes], ...]:
    """The value as it is, JSON-escaped, URL-encoded, in hex and in base64 at the three byte
    offsets."""
    return tuple((form, text.encode()) for form, text in _forms(value))


def check_no_leak(name: str, text: str | bytes, values: list[str]) -> None:
    data = text.encode() if isinstance(text, str) else text
    for value in values:
        for form, needle in leak_forms(value):
            if needle in data:
                raise E2EError(f"a planted secret appears in {name} ({form})")


# --- API test --------------------------------------------------------------------------------


def check_inventory(stacks: dict[str, dict[str, Any]], api: Api) -> dict[str, dict[str, Any]]:
    """Stacks, kinds, components and exclusions of the node engine's inventory."""
    app = stacks.get(f"compose:{APP}")
    single = stacks.get(f"container:{SINGLE}")
    assert app and single and f"container:{CIFS_USER}" in stacks, sorted(stacks)
    assert app["kind"] == "compose" and single["kind"] == "container", (app, single)
    assert not any("ferryway-agent" in k or "agent-b" in k for k in stacks), sorted(stacks)
    assert app["containers_total"] == 2 and app["containers_running"] == 2, app
    assert app["has_database"] is True and app["has_database_detected"] is True, app
    assert single["containers_total"] == 1 and single["containers_running"] == 1, single

    app_d = detail(api, app["id"])
    comps = components(app_d)
    data = comps[("bind", f"{APP_DIR}/data")]
    assert data["included"] and data["choosable"] and data["locked_reason"] is None, data
    sock = comps[("bind", "/run/docker.sock")]
    assert sock["locked_reason"] == "system_path" and not sock["included"], sock
    assert not sock["choosable"], sock
    vol = comps[("volume", f"{APP}_appdata")]
    assert vol["included"] and vol["choosable"], vol
    assert ("network", f"{APP}_default") in comps, sorted(comps)
    assert {("container", f"{APP}-web-1"), ("container", f"{APP}-db-1")} <= comps.keys()
    image = next(c for (k, _), c in comps.items() if k == "image")
    assert image["choosable"] and image["included"], image

    single_d = detail(api, single["id"])
    scomps = components(single_d)
    assert scomps[("volume", "fw-e2e-single-data")]["choosable"], sorted(scomps)
    assert scomps[("bind", SINGLE_DIR)]["included"], sorted(scomps)
    assert any(k == "image" for k, _ in scomps), sorted(scomps)

    cifs = components(detail(api, stacks[f"container:{CIFS_USER}"]["id"]))
    assert cifs[("volume", "fw-e2e-cifs")]["locked_reason"] == "network_volume", cifs
    portainer = components(detail(api, stacks["container:fw-e2e-portainer"]["id"]))
    assert portainer[("bind", "/run/docker.sock")]["locked_reason"] == "system_path"
    log("inventory: Compose project, standalone containers, system binds and CIFS volume")
    return {"app": app_d, "single": single_d}


def check_app_definition(stack: Stack, api: Api, totp: Totp, app_id: str, planted: Planted) -> None:
    wait_read_done(api, app_id)
    app = read_definition(api, app_id)  # waits for an open read too
    assert app["definition_source"] == "compose_files", app
    assert app["definition_drift"] == "none", app
    found = versions(api, app_id)
    assert len(found) == 1 and found[0]["source"] == "compose_files", found
    parts = view(api, app_id, 1)
    assert f"{APP_DIR}/compose.yaml" in parts and f"{APP_DIR}/.env" in parts, sorted(parts)
    assert f"{APP_DIR}/app.env" in parts and "docker" in parts, sorted(parts)
    assert "APP_SECRET" in parts[f"{APP_DIR}/.env"], "the .env part lost its keys"
    # Unchanged files: a second read creates no version.
    read_definition(api, app_id)
    assert len(versions(api, app_id)) == 1, versions(api, app_id)
    log("definition: compose files + .env saved once (masked view), second read: no version")

    # The clear view needs a step-up code.
    path = f"/stacks/{app_id}/definitions/1/reveal"
    api.call("POST", path, expect=(401, 403))
    clear = api.call("POST", path, headers={STEP_UP: totp.next_code()}, clear=True)
    text = "\n".join(p["content"] for p in clear["parts"])
    assert clear["masked"] is False and planted.dotenv in text and planted.inline in text
    audit = api.call("GET", "/audit?action=definition.reveal")
    assert audit["total"] == 1, audit
    log("definition: clear view only with step-up, audited")

    # A comment only: new file bytes, so a new version, but no drift.
    node = stack.node
    content = node.exec("cat", f"{APP_DIR}/compose.yaml").stdout
    node.write_file(f"{APP_DIR}/compose.yaml", "# edited by the end-to-end test\n" + content)
    app = read_definition(api, app_id)
    assert app["definition_drift"] == "none", app
    assert app["definition_source"] == "compose_files", app
    assert len(versions(api, app_id)) == 2, versions(api, app_id)
    diff = api.call("GET", f"/stacks/{app_id}/definitions/2/diff?against=1")
    diff_text = "\n".join(p["diff"] for p in diff["parts"])
    assert "+# edited by the end-to-end test" in diff_text, diff_text
    log("definition: comment-only edit -> new version, drift none")

    # A changed .env value: the service's configuration changes, so drift newer.
    node.write_file(f"{APP_DIR}/.env", f"APP_SECRET={planted.dotenv_changed}\n")
    app = read_definition(api, app_id)
    assert app["definition_drift"] == "newer", app
    node.write_file(f"{APP_DIR}/.env", f"APP_SECRET={planted.dotenv}\n")
    app = read_definition(api, app_id)
    assert app["definition_drift"] == "none", app
    log("definition: changed .env -> drift newer; restored -> none")

    # A real change the containers do not run yet.
    node.write_file(
        f"{APP_DIR}/compose.yaml",
        "# edited by the end-to-end test\n" + compose_file(planted, db_sleep="86401"),
    )
    app = read_definition(api, app_id)
    assert app["definition_drift"] == "newer", app
    assert app["definition_source"] == "docker", app
    # v3: the changed .env; v4: restored (differs from the latest, v3); v5: the real change.
    assert len(versions(api, app_id)) == 5, versions(api, app_id)
    log("definition: real change -> drift newer, source docker")

    # The project folder moved away.
    node.exec("mv", APP_DIR, APP_DIR + "-moved")
    try:
        app = read_definition(api, app_id)
        assert app["definition_drift"] == "moved", app
    finally:
        node.exec("mv", APP_DIR + "-moved", APP_DIR)
    log("definition: project folder moved -> drift moved")


def check_single(api: Api, single_id: str, node_id: str) -> None:
    wait_read_done(api, single_id)
    single = read_definition(api, single_id)
    assert single["definition_source"] == "docker", single
    assert single["definition_drift"] == "not_applicable", single
    found = versions(api, single_id)
    assert len(found) == 1 and found[0]["source"] == "docker", found
    parts = view(api, single_id, 1)
    assert list(parts) == ["docker"] and "SINGLE_TOKEN" in parts["docker"], sorted(parts)
    comps = components(single)
    vol = comps[("volume", "fw-e2e-single-data")]
    image = next(c for (k, _), c in comps.items() if k == "image")
    for comp in (vol, image):
        out = api.call("PATCH", f"/stacks/{single_id}/components/{comp['id']}", {"included": False})
        assert out["included"] is False, out
    run_inventory(api, node_id)  # rediscovery keeps the choices
    comps = components(detail(api, single_id))
    assert comps[("volume", "fw-e2e-single-data")]["included"] is False
    assert next(c for (k, _), c in comps.items() if k == "image")["included"] is False
    locked = next(c for c in detail(api, single_id)["components"] if c["kind"] == "container")
    api.call(
        "PATCH",
        f"/stacks/{single_id}/components/{locked['id']}",
        {"included": False},
        expect=(409, 422),
    )
    log("standalone container: own stack, Docker definition, volume/image choices kept")


def check_observer(api: Api, totp: Totp, app_id: str) -> None:
    """An observer sees stacks and their components, never definitions, and changes nothing."""
    password = new_password()
    api.call(
        "POST",
        "/users",
        {"username": "observer-example", "password": password, "role": "observer"},
        {STEP_UP: totp.next_code()},
    )
    observer = Api(api.base)
    started = observer.call(
        "POST", "/auth/login", {"username": "observer-example", "password": password}
    )
    query = urllib.parse.urlsplit(started["otpauth"]).query
    secret = urllib.parse.parse_qs(query)["secret"][0]
    observer.call(
        "POST",
        "/auth/mfa",
        {"challenge_id": started["challenge_id"], "code": Totp(secret).next_code()},
    )
    stacks = observer.call("GET", "/stacks")
    assert any(s["id"] == app_id for s in stacks), "the observer does not see the stack"
    seen = observer.call("GET", f"/stacks/{app_id}")
    assert seen["components"] and seen["definition_drift"], seen["name"]
    for method, path in (
        ("GET", f"/stacks/{app_id}/definitions"),
        ("GET", f"/stacks/{app_id}/definitions/1"),
        ("GET", f"/stacks/{app_id}/definitions/2/diff?against=1"),
        ("POST", f"/stacks/{app_id}/definitions/1/reveal"),
        ("POST", f"/stacks/{app_id}/definition/read"),
    ):
        observer.call(method, path, expect=403)
    api.answers += observer.answers
    log("observer: stacks and drift visible, definitions and reads refused")


def setup_portainer(stack: Stack) -> tuple[Portainer, Engine, int, int]:
    """Portainer CE in the node engine (local environment = the stage 3 node's engine) and a
    Portainer Agent in a second engine, with a registry holding the agent image (install
    step 3 pulls it)."""
    portainer = Portainer(stack.node)
    ensure_images(portainer.image, portainer.agent_image, REGISTRY_IMAGE)
    node2 = stack.start_engine(Engine(stack.project, "node2"))
    agent_url = start_agent(node2, portainer.version)
    node2.load(REGISTRY_IMAGE, env("FW_AGENT_IMAGE"), BUSYBOX_IMAGE)
    node2.docker(
        "run", "-d", "--name", "fw-e2e-registry", "-p", "127.0.0.1:5000:5000", REGISTRY_IMAGE
    )
    node2.docker("tag", env("FW_AGENT_IMAGE"), AGENT_REF)
    wait_for(
        "the registry in node2",
        lambda: node2.docker("push", "-q", AGENT_REF, check=False).returncode == 0,
        60,
        every=1,
    )
    # Pulled through Portainer at install, not taken from the engine's local images.
    node2.docker("rmi", AGENT_REF, env("FW_AGENT_IMAGE"))
    portainer.start()
    local_id = portainer.add_local_environment("fw-e2e-local")
    agent_id = portainer.add_agent_environment("fw-e2e-agent", agent_url)
    portainer.wait_environment_up(local_id)
    portainer.wait_environment_up(agent_id)
    return portainer, node2, local_id, agent_id


def environments(api: Api, instance_id: str) -> dict[str, dict[str, Any]]:
    found = api.call("GET", f"/portainer-instances/{instance_id}/environments")
    return {e["name"]: e for e in found}


def test_portainer(
    stack: Stack,
    api: Api,
    totp: Totp,
    planted: Planted,
    node_b: dict[str, Any],
    setup: tuple[Portainer, Engine, int, int],
) -> None:
    """Register the instance, match environments, install an agent, read a Portainer stack."""
    portainer, node2, local_id, agent_id = setup

    cert = api.call("POST", "/portainer-instances/certificate", {"url": portainer.url})
    assert len(cert["sha256"]) == 64 and "BEGIN CERTIFICATE" in cert["pem"], cert["subject"]
    body = {
        "name": INSTANCE,
        "url": portainer.url,
        "api_key": portainer.api_key,
        "pinned_cert_pem": cert["pem"],
    }
    api.call("POST", "/portainer-instances", body, expect=(401, 403))  # no step-up code
    instance = api.call("POST", "/portainer-instances", body, {STEP_UP: totp.next_code()})
    assert instance["tls_mode"] == "pinned" and instance["version"] == portainer.version, instance
    assert "api_key" not in instance, sorted(instance)
    tested = api.call("POST", f"/portainer-instances/{instance['id']}/test")
    assert tested["environment_count"] == 2 and tested["supported"], tested
    log(f"Portainer instance registered (pinned certificate {cert['sha256'][:12]}...)")

    node_engine = stack.node.engine_id()
    node2_engine = node2.engine_id()

    def matched() -> dict[str, dict[str, Any]] | None:
        envs = environments(api, instance["id"])
        local = envs.get("fw-e2e-local") or {}
        return envs if local.get("node_name") == node_b["name"] else None

    envs = wait_for("the local environment matched to the node", matched, 60, every=2)
    local, agent = envs["fw-e2e-local"], envs["fw-e2e-agent"]
    assert local["type"] == 1 and agent["type"] == 2, envs
    assert local["engine_id"] == node_engine and local["match"] == "matched", local
    assert agent["engine_id"] == node2_engine and agent["node_id"] is None, agent

    # The node row is linked by the matching run the save triggered (coalesced, after 1 s).
    def node_linked() -> dict[str, Any] | None:
        n = next(n for n in api.call("GET", "/nodes") if n["id"] == node_b["id"])
        return n if n["portainer_match"] == "matched" else None

    node = wait_for("the node linked to the local environment", node_linked, 30, every=1)
    assert node["portainer_endpoint_id"] == local_id, node
    log("environments matched by engine ID (local socket -> node-example-b)")

    # Agent installation through Portainer (agent environment, Engine 28).
    api.call("PATCH", "/settings/nodes", {"agent_image": AGENT_REF}, {STEP_UP: totp.next_code()})
    name = "node-example-p"
    out = api.call(
        "POST",
        "/nodes/enrollment/portainer",
        {"name": name, "instance_id": instance["id"], "endpoint_id": agent_id},
        {STEP_UP: totp.next_code()},
    )
    assert "token" not in out and "command" not in out, sorted(out)
    assert out["node_pending"]["endpoint_id"] == agent_id, out

    def connected() -> dict[str, Any] | None:
        n = next((n for n in api.call("GET", "/nodes") if n["name"] == name), None)
        return n if n and n["connected"] and n["docker_reachable"] else None

    node_p = wait_for(f"{name} enrolled through Portainer", connected, 120, every=1)
    assert node_p["docker_engine_id"] == node2_engine, "engine ID"

    # The link comes from the engine ID of the node's Hello (matching after it connects),
    # never from the enrolment token alone.
    def linked() -> dict[str, Any] | None:
        n = next((n for n in api.call("GET", "/nodes") if n["name"] == name), None)
        return n if n and n["portainer_match"] == "matched" else None

    node_p = wait_for(f"{name} linked to the agent environment", linked, 60, every=1)
    assert node_p["portainer_endpoint_id"] == agent_id, node_p

    def agent_env_linked() -> dict[str, Any] | None:
        env_ = environments(api, instance["id"])["fw-e2e-agent"]
        return env_ if env_["node_name"] == name else None

    agent = wait_for("the agent environment matched to the node", agent_env_linked, 60, every=2)
    assert agent["match"] == "matched" and agent["engine_id"] == node2_engine, agent
    labels = node2.docker(
        "inspect", "-f", '{{index .Config.Labels "io.ferryway.component"}}', "ferryway-agent"
    ).stdout.strip()
    assert labels == "agent", labels
    log(f"{name}: agent installed through Portainer, enrolled, linked to the agent environment")

    # A Portainer stack on the agent environment.
    pstack_file = (
        f"services:\n  app:\n    image: {BUSYBOX_IMAGE}\n"
        '    command: ["sleep", "86400"]\n'
        "    environment:\n      PSTACK_SECRET: ${PSTACK_SECRET}\n"
    )
    created = portainer.create_stack(
        agent_id, PSTACK, pstack_file, {"PSTACK_SECRET": planted.portainer_env}
    )
    # Portainer 2.45.5 answers the stack creation before the stack's container exists
    # (observed: no container right after the answer, one create + start event about a second
    # later, same container ID afterwards), so the inventory is repeated until it lists it.
    stacks = wait_for(
        "the Portainer stack in the inventory",
        lambda: (found := run_inventory(api, node_p["id"])).get(f"compose:{PSTACK}") and found,
        90,
        every=3,
    )
    assert "container:ferryway-agent" not in stacks, sorted(stacks)
    pst = stacks[f"compose:{PSTACK}"]
    wait_read_done(api, pst["id"])
    pst = read_definition(api, pst["id"])
    assert pst["kind"] == "portainer" and pst["portainer_stack_id"] == created["Id"], pst
    assert pst["definition_source"] == "portainer", pst
    parts = view(api, pst["id"], 1)
    names = sorted(parts)
    assert any(n.startswith("portainer/") and n.endswith(".yml") for n in names), names
    assert "PSTACK_SECRET" in parts["portainer/stack.env"], names
    log("Portainer stack matched and read from Portainer (source portainer)")


def remove_portainer_node(api: Api, totp: Totp, node2: Engine) -> None:
    node = next(n for n in api.call("GET", "/nodes") if n["name"] == "node-example-p")
    api.call(
        "POST", f"/nodes/{node['id']}/revoke", {"name": node["name"]}, {STEP_UP: totp.next_code()}
    )
    out = api.call(
        "DELETE",
        f"/nodes/{node['id']}",
        {"name": node["name"], "remove_through_portainer": True},
        {STEP_UP: totp.next_code()},
    )
    assert out["portainer_removed"] is True, out
    left = node2.docker("ps", "-a", "-q", "--filter", "name=^ferryway-agent$").stdout.strip()
    assert not left, "the agent container is still on the node"
    vols = node2.docker("volume", "ls", "-q", "--filter", "name=^ferryway-agent-state$").stdout
    assert not vols.strip(), "the agent state volume is still on the node"
    log("node deleted, agent container and state volume removed through Portainer")


def sweep_definitions(api: Api) -> None:
    """Every saved version of every stack, masked, and every diff between consecutive versions
    (their answers go through the leak check). The CIFS user's Docker description, which holds
    the volume options, is among them."""
    for st in api.call("GET", "/stacks"):
        found = sorted(v["version"] for v in versions(api, st["id"]))
        for number in found:
            parts = view(api, st["id"], number)
            if st["key"] == f"container:{CIFS_USER}":
                assert "fw-e2e-cifs" in parts["docker"], "volume missing from the description"
        for older, newer in itertools.pairwise(found):
            api.call("GET", f"/stacks/{st['id']}/definitions/{newer}/diff?against={older}")
    cifs = next(s for s in api.call("GET", "/stacks") if s["key"] == f"container:{CIFS_USER}")
    assert versions(api, cifs["id"]), "the CIFS user's definition was never read"
    log("every saved definition version viewed masked and compared")


def check_leaks(stack: Stack, api: Api, planted: Planted, extra: list[str]) -> None:
    """Planted values never reach an API answer (except the clear view), a log, or the
    database file in clear. ``extra``: one-time secrets of the setup and enrolment (shown once
    by design, so checked against the logs only)."""
    values = planted.values()
    api.call("GET", "/audit?limit=500")
    for where, text in api.answers:
        check_no_leak(f"the answer of {where}", text, values)
    values = values + extra
    logs = {name: stack.logs(name) for name in (stack.container("app"), stack.container("caddy"))}
    for engine in stack.engines:
        for name in engine.docker("ps", "-a", "--format", "{{.Names}}").stdout.split():
            if "ferryway-agent" in name or name.startswith(stack.project):
                result = engine.docker("logs", name, check=False)
                logs[f"{name} ({engine.label})"] = result.stdout + result.stderr
    for name, text in logs.items():
        check_no_leak(f"the log of {name}", text, values)
    app = stack.container("app")
    stored = b""
    for suffix in ("", "-wal"):
        path = f"/data/ferryway.sqlite{suffix}"
        result = subprocess.run(  # noqa: S603
            ["docker", "cp", f"{app}:{path}", "-"],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if result.returncode != 0 and not suffix:
            raise E2EError("the database file could not be copied")
        stored += result.stdout if result.returncode == 0 else b""
    # Recent rows may sit in the write-ahead log only: both files together hold the data.
    if APP.encode() not in stored:
        raise E2EError("the database copy does not hold the stack names: scan not valid")
    check_no_leak("the database files", stored, values)
    log(f"no planted secret in {len(api.answers)} API answers, {len(logs)} logs, the database")


def test_stage4(
    stack: Stack, api: Api, totp: Totp, node_b: dict[str, Any], extra: list[str]
) -> None:
    """Stage 4 on top of the stage 3 flow; ``node_b`` is the stage 3 node still active (its
    agent runs in the node engine), ``extra`` the secrets collected so far."""
    planted = Planted()
    deploy_fixtures(stack.node, stack.project, planted)
    setup = setup_portainer(stack)
    portainer, node2 = setup[0], setup[1]
    t0 = time.monotonic()
    stacks = run_inventory(api, node_b["id"])
    log(f"inventory of {node_b['name']} in {time.monotonic() - t0:.1f}s: {len(stacks)} stacks")
    found = check_inventory(stacks, api)
    check_app_definition(stack, api, totp, found["app"]["id"], planted)
    check_single(api, found["single"]["id"], node_b["id"])
    check_observer(api, totp, found["app"]["id"])
    test_portainer(stack, api, totp, planted, node_b, setup)
    cifs = run_inventory(api, node_b["id"])[f"container:{CIFS_USER}"]
    wait_read_done(api, cifs["id"])
    sweep_definitions(api)
    planted.others += [portainer.api_key, portainer.password]
    check_leaks(stack, api, planted, extra)
    remove_portainer_node(api, totp, node2)
