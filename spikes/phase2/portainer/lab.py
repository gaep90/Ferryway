"""Throwaway lab for the Portainer API checks: two Docker-in-Docker nodes with Portainer Agent,
one Portainer CE server, one small Git server. Standard library only.

Every Docker object on this host is named ``<prefix>-*`` (``P2_PREFIX``, default
``p2-portainer-api``, plus the version); :meth:`Lab.down` removes only those. All values are
invented. Passwords, API keys, tokens and environment values never reach the log: they are
registered with :func:`secret` and masked, and answers are printed field by field.
"""

import contextlib
import json
import os
import re
import secrets as pysecrets
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = os.environ.get("P2_PREFIX", "p2-portainer-api")
ENGINES = {"a": "docker:28.0.4-dind", "b": "docker:29.10.0-dind"}
APP = "example/local-app:1"  # built locally: no registry has it
_SECRETS: list[str] = []
RESULTS = {"PASS": 0, "FAIL": 0}


def secret(value: str) -> str:
    _SECRETS.append(value)
    return value


def say(text: str) -> None:
    for s in _SECRETS:
        text = text.replace(s, "<masked>")
    print(text, flush=True)


def check(ok: bool, text: str) -> None:
    """A stated expectation. A FAIL is a finding, not a reason to rerun."""
    RESULTS["PASS" if ok else "FAIL"] += 1
    say(f"  {'PASS' if ok else 'FAIL'}: {text}")


def head(text: str) -> None:
    say(f"\n== {text}")


def run(*args: str, ok: bool = True, stdin: bytes | None = None) -> str:
    p = subprocess.run(args, input=stdin, capture_output=True)
    if ok and p.returncode:
        raise RuntimeError(f"{args[:4]} failed: {p.stderr.decode()[-400:]}")
    return (p.stdout + (b"" if ok else p.stderr)).decode(errors="replace").strip()


class Lab:
    def __init__(self, version: str) -> None:
        self.version = version
        self.p = f"{PREFIX}-{version.replace('.', '')}"
        self.net = f"{self.p}-net"
        self.password = secret("lab-" + pysecrets.token_urlsafe(18))
        self.key = ""
        self.base = ""
        self.env: dict[str, int] = {}

    # --- lifecycle

    def down(self) -> None:
        names = run("docker", "ps", "-aq", "--filter", f"name=^/{self.p}-").split()
        if names:
            run("docker", "rm", "-f", "-v", *names)
        vols = [
            v for v in run("docker", "volume", "ls", "-q").split() if v.startswith(self.p + "-")
        ]
        if vols:
            run("docker", "volume", "rm", *vols)
        run("docker", "network", "rm", self.net, ok=False)

    def up(self) -> None:
        self.down()
        run("docker", "network", "create", self.net)
        for e, image in ENGINES.items():
            run(
                "docker", "run", "-d", "--privileged", "--name", f"{self.p}-node-{e}",
                "--network", self.net, "-e", "DOCKER_TLS_CERTDIR=", image,
            )  # fmt: skip
        for e in ENGINES:
            wait(lambda e=e: "Server" in self.d(e, "version", ok=False), 90, f"engine {e}")
            for image in ("alpine:3.22", f"portainer/agent:{self.version}"):
                self.load(e, image)
            self.d(e, "run", "-d", "--name", "pagent", "-p", "9001:9001", "--restart", "always",
                   "-v", "/var/run/docker.sock:/var/run/docker.sock",
                   "-v", "/var/lib/docker/volumes:/var/lib/docker/volumes",
                   f"portainer/agent:{self.version}")  # fmt: skip
        self.d("a", "tag", "alpine:3.22", APP)
        self.d("b", "tag", "alpine:3.22", APP)
        self.portainer("portainer")
        self.setup()

    def load(self, engine: str, image: str) -> None:
        save = subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE)
        subprocess.run(
            ["docker", "exec", "-i", f"{self.p}-node-{engine}", "docker", "load"],
            stdin=save.stdout, check=True, capture_output=True,
        )  # fmt: skip

    def d(self, engine: str, *args: str, ok: bool = True) -> str:
        """``docker ...`` inside a node."""
        return run("docker", "exec", f"{self.p}-node-{engine}", "docker", *args, ok=ok)

    def portainer(self, name: str, version: str | None = None) -> str:
        """A Portainer server container with its own volume; sets :attr:`base`; returns the
        setup token of a new instance ("" when none is printed)."""
        c = f"{self.p}-{name}"
        run("docker", "run", "-d", "--name", c, "--network", self.net, "-p", "127.0.0.1::9000",
            "-v", f"{c}-data:/data", f"portainer/portainer-ce:{version or self.version}")  # fmt: skip
        self.attach(name)
        return self.token(name)

    def attach(self, name: str) -> None:
        port = run("docker", "port", f"{self.p}-{name}", "9000/tcp").splitlines()[0]
        self.base = "http://127.0.0.1:" + port.rsplit(":", 1)[1]
        wait(lambda: self.call("GET", "/api/status", auth={})[0] == 200, 60, "Portainer")

    def token(self, name: str) -> str:
        logs = re.sub(
            r"\x1b\[[0-9;]*m", "", run("docker", "logs", f"{self.p}-{name}", ok=False)
        )
        m = re.search(r"setup_token=\[?([A-Za-z0-9_-]+)", logs)
        return secret(m.group(1)) if m else ""

    def setup(self) -> None:
        tok = self.token("portainer")
        login = {"Username": "admin", "Password": self.password}
        head_ = {"X-Setup-Token": tok} if tok else {}
        self.must("POST", "/api/users/admin/init", login, auth=head_)
        self.key = self.api_key("admin", self.password)
        for e in ENGINES:
            form = {"Name": f"node-example-{e}", "EndpointCreationType": "2",
                    "URL": f"tcp://{self.p}-node-{e}:9001", "TLS": "true",
                    "TLSSkipVerify": "true", "TLSSkipClientVerify": "true"}  # fmt: skip
            self.env[e] = self.must("POST", "/api/endpoints", form=form)["Id"]

    def api_key(self, user: str, password: str) -> str:
        jwt = self.must("POST", "/api/auth", {"Username": user, "Password": password}, auth={})
        bearer = {"Authorization": "Bearer " + secret(jwt["jwt"])}
        me = self.must("GET", "/api/users/me", auth=bearer)
        body = {"password": password, "description": "lab"}
        raw = self.must("POST", f"/api/users/{me['Id']}/tokens", body, auth=bearer)["rawAPIKey"]
        return secret(raw)

    # --- HTTP

    def call(self, method: str, path: str, body: Any = None, form: dict[str, Any] | None = None,
             auth: dict[str, str] | None = None, timeout: float = 300, raw: bool = False,
             ) -> tuple[int, Any, float]:  # fmt: skip
        """``(status, answer, seconds)``; status 0 = no answer (timeout, connection)."""
        headers = dict({"X-API-Key": self.key} if auth is None else auth)
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        if form is not None:
            b = "lab" + pysecrets.token_hex(8)
            out = b""
            for k, v in form.items():
                f = f'; filename="{k}"' if isinstance(v, bytes) else ""
                out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"{f}\r\n\r\n'.encode()
                out += (v if isinstance(v, bytes) else str(v).encode()) + b"\r\n"
            data = out + f"--{b}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={b}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        t = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status, content = r.status, r.read()
        except urllib.error.HTTPError as err:
            status, content = err.code, err.read()
        except OSError:
            return 0, None, time.time() - t
        took = time.time() - t
        if raw:
            return status, content, took
        try:
            return status, json.loads(content) if content else None, took
        except ValueError:
            return status, None, took

    def must(self, method: str, path: str, *a: Any, **k: Any) -> Any:
        status, data, _ = self.call(method, path, *a, **k)
        if status not in (200, 204):
            raise RuntimeError(f"{method} {path.split('?')[0]} -> {status} {message(data)}")
        return data

    # --- stacks

    def create(self, name: str, compose: str, env: dict[str, str] | None = None,
               node: str = "a") -> dict[str, Any]:  # fmt: skip
        pairs = [{"name": k, "value": secret(v)} for k, v in (env or {}).items()]
        body = {"name": name, "stackFileContent": compose, "env": pairs}
        s = self.must(
            "POST", f"/api/stacks/create/standalone/string?endpointId={self.env[node]}", body
        )
        return self.settled(s["Id"])

    def settled(self, sid: int) -> dict[str, Any]:
        wait(lambda: self.stack(sid).get("Status") != 3, 90, f"stack {sid} to settle")
        return self.stack(sid)

    def stack(self, sid: int) -> dict[str, Any]:
        status, data, _ = self.call("GET", f"/api/stacks/{sid}")
        return data if status == 200 else {"gone": status}

    def show(self, s: dict[str, Any]) -> str:
        """The fields that matter, no values of the environment."""
        node = {v: k for k, v in self.env.items()}.get(s.get("EndpointId", 0), "?")
        rc = s.get("ResourceControl") or {}
        git = s.get("GitConfig") or {}
        return (
            f"id={s.get('Id')} name={s.get('Name')} node={node} status={s.get('Status')} "
            f"env={[p['name'] for p in s.get('Env') or []]} "
            f"access(users={len(rc.get('UserAccesses') or [])},adminOnly={rc.get('AdministratorsOnly')}) "
            f"git={bool(git)} webhook={bool((s.get('AutoUpdate') or {}).get('Webhook'))} "
            f"interval={(s.get('AutoUpdate') or {}).get('Interval') or '-'}"
        )

    def migrate(self, sid: int, to: str, frm: str | None = None, timeout: float = 300,
                **extra: Any) -> tuple[int, Any, float]:  # fmt: skip
        q = f"?endpointId={self.env[frm]}" if frm else ""
        body = {"EndpointID": self.env[to], **extra}
        return self.call("POST", f"/api/stacks/{sid}/migrate{q}", body, timeout=timeout)

    def ps(self, node: str, project: str) -> list[dict[str, str]]:
        out = self.d(node, "ps", "-a", "--no-trunc", "--filter",
                     f"label=com.docker.compose.project={project}",
                     "--format", "{{json .}}")  # fmt: skip
        rows = [json.loads(line) for line in out.splitlines()]
        return [{"id": r["ID"], "name": r["Names"], "state": r["State"]} for r in rows]

    def states(self, project: str) -> str:
        parts = []
        for e in ENGINES:
            rows = self.ps(e, project)
            vols = self.d(e, "volume", "ls", "-q", "--filter",
                          f"label=com.docker.compose.project={project}").split()  # fmt: skip
            nets = self.d(e, "network", "ls", "--format", "{{.Name}}", "--filter",
                          f"label=com.docker.compose.project={project}").split()  # fmt: skip
            parts.append(
                f"{e}: containers={[(r['name'], r['state']) for r in rows]} volumes={vols} networks={nets}"
            )
        return " | ".join(parts)

    def running(self, node: str, project: str) -> int:
        return sum(r["state"] == "running" for r in self.ps(node, project))

    def hold(self, node: str, project: str) -> list[str]:
        """What Ferryway's RELOCATE stop leaves: containers stopped, restart policy "no"."""
        ids = [r["id"] for r in self.ps(node, project)]
        self.d(node, "update", "--restart=no", *ids)
        self.d(node, "stop", "-t", "2", *ids)
        return ids

    def timeline(self, project: str, since: float) -> list[tuple[float, str, str, str]]:
        """Container start/die/destroy events of both nodes since ``since``, in order (one
        kernel clock)."""
        rows = []
        for e in ENGINES:
            out = self.d(e, "events", "--since", f"{since:.3f}", "--until", f"{time.time():.3f}",
                         "--filter", "type=container", "--filter",
                         f"label=com.docker.compose.project={project}", "--format",
                         "{{.TimeNano}} {{.Action}} {{index .Actor.Attributes \"name\"}}")  # fmt: skip
            for line in out.splitlines():
                ns, action, name = line.split(" ", 2)
                if action in ("create", "start", "die", "destroy"):
                    rows.append((int(ns) / 1e9 - since, e, action, name))
        return sorted(rows)

    def say_timeline(self, project: str, since: float) -> list[tuple[float, str, str, str]]:
        rows = self.timeline(project, since)
        for t, e, action, name in rows:
            say(f"    +{t:6.2f}s node {e}: {action} {name}")
        return rows


def overlap(rows: list[tuple[float, str, str, str]]) -> float:
    """Seconds between the first start on b and the last stop on a."""
    up = [t for t, e, a, _ in rows if e == "b" and a == "start"]
    dead = [t for t, e, a, _ in rows if e == "a" and a == "die"]
    return max(0.0, max(dead) - min(up)) if up and dead else 0.0


def message(data: Any) -> str:
    """Portainer's error text (these runs hold invented data only), shortened."""
    if not isinstance(data, dict):
        return ""
    return f"{data.get('message', '')} / {str(data.get('details', ''))[:260]}"


def wait(fn: Any, seconds: float, what: str) -> None:
    end = time.time() + seconds
    while time.time() < end:
        with contextlib.suppress(RuntimeError, OSError):
            if fn():
                return
        time.sleep(0.5)
    raise RuntimeError(f"timed out waiting for {what}")


def background(fn: Any) -> tuple[threading.Thread, list[Any]]:
    box: list[Any] = []
    t = threading.Thread(target=lambda: box.append(fn()))
    t.start()
    return t, box


