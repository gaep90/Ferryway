"""Portainer CE for the end-to-end tests: the server and its agent run inside node engines
(:class:`fwe2e.Engine`), driven through Portainer's HTTP API (standard library only).

Versions are pinned (stage 4 design: 2.45.x and 2.39.x are supported). The flow follows the
stage 4 tool checks (``spikes/stage4``, K3 and K9): first administrator through the setup
token printed in the server log, an API key, a local-socket environment
(``EndpointCreationType`` 1) and an agent environment (``EndpointCreationType`` 2, the
documented ``portainer/agent`` container on port 9001). The administrator password and the API
key are generated per run; they never leave the test network.
"""

import json
import os
import re
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from fwe2e import AGENT_NETWORK, E2EError, Engine, log, wait_for

# One pinned patch per supported line (owner decision of 10 Dec: 2.45.x and 2.39.x), the latest
# on Docker Hub when pinned (2.39.9 pushed 2026-11-18, 2.45.5 pushed 2026-12-09).
# FW_PORTAINER_VERSION picks the line ("2.39", "2.39.x") or an exact tag ("2.39.9"); default 2.45.
PINNED = {"2.45": "2.45.5", "2.39": "2.39.9"}


def resolve_version(value: str) -> str:
    """The image tag for ``FW_PORTAINER_VERSION``: a line (``2.39``, ``2.39.x``) gives its
    pinned patch, an exact ``major.minor.patch`` tag is used as it is."""
    value = value.strip() or "2.45"
    line = value.removesuffix(".x")
    if line in PINNED:
        return PINNED[line]
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise E2EError(f"FW_PORTAINER_VERSION={value!r}: a line ({', '.join(PINNED)}) or a tag")
    return value


PORTAINER_VERSION = resolve_version(os.environ.get("FW_PORTAINER_VERSION", ""))
ADMIN = "admin"  # Portainer's first administrator (Portainer's own default name)


class Portainer:
    """Portainer CE server in ``engine`` (its local-socket environment is that engine),
    published on the engine's port 9443 (``https://<engine alias>:9443``, Portainer's generated
    self-signed certificate)."""

    def __init__(self, engine: Engine, version: str = PORTAINER_VERSION) -> None:
        self.engine = engine
        self.version = version
        self.image = f"portainer/portainer-ce:{version}"
        self.agent_image = f"portainer/agent:{version}"
        self.container = "fw-e2e-portainer"
        self.url = f"https://{engine.alias}:9443"
        self.password = "e2e-" + secrets.token_urlsafe(18)
        self.api_key = ""
        self._tls: ssl.SSLContext | None = None

    def tls(self) -> ssl.SSLContext:
        """Trust only the certificate Portainer presents (its generated certificate names
        localhost only, K11): the same pinning as the central's, hostname check off."""
        if self._tls is None:
            pem = ssl.get_server_certificate((self.engine.alias, 9443), timeout=10)
            ctx = ssl.create_default_context(cadata=pem)
            ctx.check_hostname = False
            self._tls = ctx
        return self._tls

    # --- HTTP -------------------------------------------------------------------------------

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        form: dict[str, str] | None = None,
        expect: tuple[int, ...] = (200, 204),
        auth: dict[str, str] | None = None,
    ) -> Any:
        headers = dict(auth if auth is not None else {"X-API-Key": self.api_key})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if form is not None:
            boundary = "fw-e2e-" + secrets.token_hex(8)
            parts = [
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                for k, v in form.items()
            ]
            data = ("".join(parts) + f"--{boundary}--\r\n").encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=120, context=self.tls()) as resp:  # noqa: S310
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as err:
            status, raw = err.code, err.read()
        if status not in expect:
            raise E2EError(f"Portainer {method} {path.split('?')[0]} -> {status}: {raw[:200]!r}")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return raw

    # --- server -----------------------------------------------------------------------------

    def forget_certificate(self) -> None:
        """The server presents another certificate now: a new one, or the restored old one."""
        self._tls = None

    def run_empty(self) -> None:
        """The server on a new data volume, up to its first page."""
        self._tls = None
        log(f"starting Portainer CE {self.version} in {self.engine.label}")
        self.engine.load(self.image)
        self.engine.docker(
            "run", "-d", "--name", self.container, "--network", AGENT_NETWORK,
            "-p", "9443:9443", "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-v", "fw-e2e-portainer-data:/data", self.image,
        )  # fmt: skip

        def up() -> bool:
            try:
                self.call("GET", "/api/status", auth={})
            except (OSError, E2EError):
                return False
            return True

        wait_for("Portainer to answer", up, 90, every=1)

    def start(self) -> None:
        self.run_empty()
        logs = self.engine.docker("logs", self.container, check=False)
        text = re.sub(r"\x1b\[[0-9;]*m", "", logs.stdout + logs.stderr)
        token = re.search(r"setup_token=\[?([A-Za-z0-9_-]+)", text)
        setup = {"X-Setup-Token": token.group(1)} if token else {}
        login = {"Username": ADMIN, "Password": self.password}
        self.call("POST", "/api/users/admin/init", login, auth=setup)
        jwt = self.call("POST", "/api/auth", login, auth={})
        bearer = {"Authorization": "Bearer " + jwt["jwt"]}
        me = self.call("GET", "/api/users/me", auth=bearer)
        key = self.call(
            "POST",
            f"/api/users/{me['Id']}/tokens",
            {"password": self.password, "description": "fw-e2e"},
            auth=bearer,
        )
        self.api_key = key["rawAPIKey"]
        running = self.call("GET", "/api/status")["Version"]
        if running != self.version:
            raise E2EError(f"image {self.image} runs Portainer {running}")
        log(f"Portainer {running} ready, API key created")

    def add_local_environment(self, name: str) -> int:
        env = self.call("POST", "/api/endpoints", form={"Name": name, "EndpointCreationType": "1"})
        return int(env["Id"])

    def add_agent_environment(self, name: str, agent_url: str) -> int:
        form = {
            "Name": name,
            "EndpointCreationType": "2",
            "URL": agent_url,
            "TLS": "true",
            "TLSSkipVerify": "true",
            "TLSSkipClientVerify": "true",
        }
        return int(self.call("POST", "/api/endpoints", form=form)["Id"])

    def wait_environment_up(self, endpoint_id: int) -> None:
        def up() -> bool:
            env = self.call("GET", f"/api/endpoints/{endpoint_id}")
            return bool(env.get("Status") == 1)

        wait_for(f"Portainer environment {endpoint_id} up", up, 60, every=1)

    def create_stack(
        self, endpoint_id: int, name: str, compose: str, env: dict[str, str]
    ) -> dict[str, Any]:
        body = {
            "Name": name,
            "StackFileContent": compose,
            "Env": [{"name": k, "value": v} for k, v in env.items()],
        }
        query = urllib.parse.urlencode({"endpointId": endpoint_id})
        stack: dict[str, Any] = self.call(
            "POST", f"/api/stacks/create/standalone/string?{query}", body
        )
        return stack

    # --- Git stacks (docs/dev/phase2-portainer-design.md, 1.3) ---------------------------------

    @property
    def sources(self) -> bool:
        """Since 2.44 the polling interval belongs to the Git source, not to the stack."""
        return not self.version.startswith("2.39")

    def stack(self, stack_id: int) -> dict[str, Any]:
        """The record. It holds the webhook's id and the environment values: never printed."""
        out: dict[str, Any] = self.call("GET", f"/api/stacks/{stack_id}")
        return out

    def create_git_stack(self, endpoint_id: int, body: dict[str, Any], poll: str) -> int:
        """A stack from a repository, polled every ``poll``; returns its id once it is active."""
        auto = {"Webhook": body.pop("Webhook"), "Interval": poll}
        query = urllib.parse.urlencode({"endpointId": endpoint_id})
        path = f"/api/stacks/create/standalone/repository?{query}"
        sid = int(self.call("POST", path, {**body, "AutoUpdate": auto})["Id"])
        # 2.45 answers before the deployment has ended.
        wait_for(f"the Git stack {body['Name']}", lambda: self.stack(sid)["Status"] == 1, 120, 1)
        if self.sources:
            source = self.stack(sid)["GitSourceId"]
            self.call("PUT", f"/api/gitops/sources/{source}", {"interval": poll})
        return sid

    def use_token(self, stack_id: int, user: str, token: str) -> None:
        """2.39: the stack signs in to its repository with a token (``RepositoryAuthorizationType``
        1, sent as ``Bearer``)."""
        record = self.stack(stack_id)
        git, auto = record["GitConfig"], record["AutoUpdate"]
        body = {
            "AutoUpdate": {"Webhook": auto["Webhook"], "Interval": auto["Interval"]},
            "Env": record["Env"],
            "RepositoryReferenceName": git["ReferenceName"],
            "RepositoryAuthentication": True,
            "RepositoryUsername": user,
            "RepositoryPassword": token,
            "RepositoryAuthorizationType": 1,
        }
        path = f"/api/stacks/{stack_id}/git?endpointId={record['EndpointId']}"
        self.call("POST", path, body)

    def allow_user(self, stack_id: int, name: str) -> int:
        """Give a new Portainer user access to a stack; returns the user's id."""
        login = {"Username": name, "Password": "e2e-" + secrets.token_urlsafe(18), "Role": 2}
        user = int(self.call("POST", "/api/users", login)["Id"])
        control = self.stack(stack_id)["ResourceControl"]["Id"]
        body = {"Public": False, "AdministratorsOnly": False, "Users": [user], "Teams": []}
        self.call("PUT", f"/api/resource_controls/{control}", body)
        return user

    def webhook(self, hook: str) -> int:
        """The Git webhook, as a Git server calls it (no login): the HTTP status. The id is
        enough to redeploy the stack, so no error names it."""
        url = f"{self.url}/api/stacks/webhooks/{hook}"
        req = urllib.request.Request(url, data=b"", method="POST")  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=120, context=self.tls()) as resp:  # noqa: S310
                return int(resp.status)
        except urllib.error.HTTPError as err:
            return int(err.code)
        except OSError as err:
            raise E2EError(f"the webhook got no answer ({type(err).__name__})") from None


def start_agent(engine: Engine, version: str = PORTAINER_VERSION) -> str:
    """Portainer Agent in ``engine`` with Portainer's documented command (port 9001); returns
    the agent environment URL."""
    image = f"portainer/agent:{version}"
    engine.load(image)
    engine.docker(
        "run", "-d", "--name", "fw-e2e-pagent", "-p", "9001:9001", "--restart", "always",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", "/var/lib/docker/volumes:/var/lib/docker/volumes", image,
    )  # fmt: skip
    time.sleep(1)
    return f"tcp://{engine.alias}:9001"
