"""A fake Portainer API for tests (``httpx2.MockTransport``), with the response field sets seen
on Portainer CE 2.45.5 and 2.39.9 (``spikes/stage4/REPORT.md`` K3, K9, K10). Every value is
invented; ``EdgeKey`` and ``AzureCredentials`` carry planted values that must never leave the
client."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx2 as httpx

from tests import portainer_archives
from tests.inventory_fixtures import ENGINE_ID
from tests.secrets_fixtures import (
    GIT_SECRET,
    PORTAINER_ENV_SECRET,
    PORTAINER_KEY,
    PORTAINER_PEM_VALUE,
)

EDGE_KEY_PLANTED = "test-only-edge-key-value"
AZURE_PLANTED = "test-only-azure-value"

ENDPOINT_KEYS_COMMON = {
    "Agent": {"Version": ""},
    "AzureCredentials": {"ApplicationID": "", "TenantID": "", "AuthenticationKey": AZURE_PLANTED},
    "ComposeSyntaxMaxVersion": "",
    "ContainerEngine": "docker",
    "Edge": {},
    "EdgeCheckinInterval": 0,
    "EdgeID": "",
    "EdgeKey": EDGE_KEY_PLANTED,
    "GroupId": 1,
    "Heartbeat": False,
    "Kubernetes": {},
    "LastCheckInDate": 0,
    "PostInitMigrations": {},
    "PublicURL": "",
    "SecuritySettings": {},
    "Snapshots": [],
    "TLSConfig": {},
    "UserTrusted": False,
}
ENDPOINT_KEYS_2_39 = {
    "AuthorizedTeams": [],
    "AuthorizedUsers": [],
    "Gpus": [],
    "TagIds": [],
    "Tags": [],
    "TeamAccessPolicies": {},
    "UserAccessPolicies": {},
}


def endpoint(
    eid: int, name: str, etype: int, status: int = 1, version: str = "2.45.5"
) -> dict[str, Any]:
    item: dict[str, Any] = {
        **ENDPOINT_KEYS_COMMON,
        "Id": eid,
        "Name": name,
        "Type": etype,
        # Portainer keeps 1 for an Edge Agent that is gone: only the heartbeat tells.
        "Status": 1 if etype == 4 else status,
        "Heartbeat": etype == 4 and status == 1,
        "EdgeCheckinInterval": 1 if etype == 4 else 5,
        "URL": "tcp://node.example.test:9001" if etype == 2 else "unix:///var/run/docker.sock",
    }
    if version.startswith("2.39"):
        item.update(ENDPOINT_KEYS_2_39)
    if etype == 2:
        item["Agent"] = {"Version": version}
    return item


def stack_record(
    sid: int,
    name: str,
    endpoint_id: int,
    *,
    version: str = "2.45.5",
    git: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "Id": sid,
        "Name": name,
        "Type": 2,
        "EndpointId": endpoint_id,
        "EntryPoint": "docker-compose.yml",
        "Env": [
            {"name": "APP_SECRET", "value": PORTAINER_ENV_SECRET},
            {"name": "APP_KEY", "value": PORTAINER_PEM_VALUE},
        ],
        "ProjectPath": f"/data/compose/{sid}",
        "Status": 1,
        "CreationDate": 1,
        "CreatedBy": "admin",
        "UpdateDate": 0,
        "UpdatedBy": "",
        "AdditionalFiles": [],
        "AutoUpdate": None,
        "GitConfig": git,
        "Option": None,
        "FromAppTemplate": False,
        "Namespace": "",
        "ResourceControl": None,
        "SwarmId": "",
    }
    if version.startswith("2.45"):
        item["DeploymentStartStatus"] = None
        item["DeploymentStatus"] = []
    return item


GIT_2_39 = {
    "URL": f"http://deploy:{GIT_SECRET}@git.example.test/team/app.git",
    "ReferenceName": "refs/heads/main",
    "ConfigFilePath": "docker-compose.yml",
    "Authentication": {
        "Username": "deploy",
        "Password": "",
        "AuthorizationType": 0,
        "GitCredentialID": 0,
    },
    "ConfigHash": "abc123",
    "TLSSkipVerify": False,
}


class BackupPart:
    """``POST /api/backup``: every call takes the next of ``backup_modes`` (``ok`` when there is
    none left): ``ok``, ``no_database`` (a 200 without ``portainer.db``), ``cut`` (the connection
    drops in the middle), ``fips``, ``clear`` or an HTTP status."""

    def __init__(self) -> None:
        self.backup_modes: list[str] = []
        self.backups = 0
        self.backup_running = False
        self.backup_gate: asyncio.Event | None = None
        """Set: a backup answers only when the event is set, like one behind a deployment."""
        self.archive: bytes = b""
        """The last archive answered."""

    async def answer(self, request: httpx.Request) -> httpx.Response:
        self.backups += 1
        mode = self.backup_modes.pop(0) if self.backup_modes else "ok"
        password = json.loads(request.content).get("password") or ""
        assert len(password) == 43, "the archive would hold the stacks' values in clear"
        self.backup_running = True
        try:
            if self.backup_gate is not None:
                await self.backup_gate.wait()
        finally:
            self.backup_running = False
        if mode.isdigit():
            return httpx.Response(int(mode), json={"message": "failed", "details": "failed"})
        files = dict(portainer_archives.FILES)
        if mode == "no_database":
            del files["portainer.db"]
        clear = portainer_archives.tar_gz(files)
        if mode == "clear":
            self.archive = clear
        elif mode == "fips":
            self.archive = portainer_archives.encrypt(clear, password, b"FIPS-AES256-GCM")
        else:
            self.archive = portainer_archives.encrypt(clear, password)
        if mode == "cut":
            return httpx.Response(200, content=self._cut(request))
        return httpx.Response(200, content=self.archive)

    async def _cut(self, request: httpx.Request) -> AsyncIterator[bytes]:
        yield self.archive[: len(self.archive) // 2]
        raise httpx.RemoteProtocolError("peer closed connection", request=request)


@dataclass
class FakePortainer:
    version: str = "2.45.5"
    endpoints: list[dict[str, Any]] = field(default_factory=list)
    engine_ids: dict[int, str] = field(default_factory=dict)
    stacks: list[dict[str, Any]] = field(default_factory=list)
    files: dict[int, str] = field(default_factory=dict)
    edge_stacks: dict[int, tuple[str, str]] = field(default_factory=dict)
    """Edge Stacks: name and Compose file by ID."""
    key: str = PORTAINER_KEY
    down: bool = False
    start_status: int = 204
    create_status: int = 201
    create_answer: bytes | None = None
    """Raw body of a successful create (None: the Engine's JSON)."""
    pull_status: int = 200
    pull_lines: list[dict[str, Any]] = field(
        default_factory=lambda: [{"status": "Pulling"}, {"status": "Done"}]
    )
    requests: list[tuple[str, str]] = field(default_factory=list)
    bodies: dict[str, Any] = field(default_factory=dict)
    containers: dict[str, dict[str, Any]] = field(default_factory=dict)
    backup: BackupPart = field(default_factory=BackupPart)
    closes_database: bool = False
    """As 2.39: a read during a backup gets 401 although its key is valid."""

    @classmethod
    def with_node(cls, version: str = "2.45.5") -> "FakePortainer":
        fake = cls(version=version)
        fake.endpoints = [
            endpoint(1, "local", 1, version=version),
            endpoint(2, "node-env", 2, version=version),
            endpoint(3, "edge", 4, status=2, version=version),
            endpoint(4, "k8s", 7, version=version),
        ]
        fake.engine_ids = {1: "LOCAL:ENGINE:ID", 2: ENGINE_ID}
        return fake

    def transport(self, _access: Any = None) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> Any:
        path = request.url.path
        self.requests.append((request.method, path))
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if self.closes_database and self.backup.backup_running:
            return httpx.Response(401, json={"message": "Unauthorized"})
        if request.headers.get("X-API-Key") != self.key:
            return httpx.Response(401, json={"message": "Unauthorized"})
        method = request.method
        if path == "/api/status":
            return httpx.Response(200, json={"Version": self.version, "InstanceID": "x"})
        if path == "/api/backup" and method == "POST":
            return self.backup.answer(request)
        if path == "/api/endpoints":
            return httpx.Response(200, json=self.endpoints)
        parts = path.strip("/").split("/")
        if parts[:2] == ["api", "endpoints"] and len(parts) >= 4 and parts[3] == "docker":
            return self._docker(method, int(parts[2]), "/" + "/".join(parts[4:]), request)
        if path == "/api/stacks":
            filters = json.loads(request.url.params.get("filters", "{}"))
            eid = filters.get("EndpointID")
            return httpx.Response(
                200, json=[s for s in self.stacks if eid is None or s["EndpointId"] == eid]
            )
        if parts[:2] == ["api", "edge_stacks"] and len(parts) >= 3:
            edge = self.edge_stacks.get(int(parts[2]))
            if edge is None:
                return httpx.Response(404, json={"message": "not found"})
            if parts[3:] == ["file"]:
                return httpx.Response(200, json={"StackFileContent": edge[1]})
            return httpx.Response(200, json={"Id": int(parts[2]), "Name": edge[0]})
        if parts[:2] == ["api", "stacks"] and len(parts) == 3:
            for s in self.stacks:
                if s["Id"] == int(parts[2]):
                    return httpx.Response(200, json=s)
            return httpx.Response(404, json={"message": "not found"})
        if parts[:2] == ["api", "stacks"] and len(parts) == 4 and parts[3] == "file":
            sid = int(parts[2])
            if sid in self.files:
                return httpx.Response(200, json={"StackFileContent": self.files[sid]})
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(404, json={"message": "unknown"})

    def _docker(self, method: str, eid: int, sub: str, request: httpx.Request) -> httpx.Response:
        if sub == "/info":
            if eid not in self.engine_ids:
                return httpx.Response(500, json={"message": "unreachable"})
            return httpx.Response(200, json={"ID": self.engine_ids[eid], "Name": "node"})
        if sub == "/images/create" and method == "POST":
            self.bodies["pull"] = dict(request.url.params)
            if self.pull_status != 200:
                return httpx.Response(self.pull_status, json={"message": "pull failed"})
            body = "\n".join(json.dumps(line) for line in self.pull_lines) + "\n"
            return httpx.Response(200, content=body.encode())
        if sub == "/containers/create" and method == "POST":
            if self.create_status != 201:
                return httpx.Response(self.create_status, json={"message": "Conflict"})
            name = request.url.params.get("name", "")
            if name in self.containers:
                return httpx.Response(409, json={"message": "Conflict"})
            self.bodies["create"] = json.loads(request.content)
            self.containers[name] = {"state": "created", "eid": eid}
            if self.create_answer is not None:
                return httpx.Response(201, content=self.create_answer)
            return httpx.Response(201, json={"Id": "f" * 64, "Warnings": []})
        if sub.endswith("/start") and method == "POST":
            if self.start_status != 204:
                return httpx.Response(
                    self.start_status,
                    json={"message": "starting container with non-empty request body"},
                )
            self._set_state("running")
            return httpx.Response(204)
        if sub.endswith("/restart") and method == "POST":
            self._set_state("running")
            return httpx.Response(204)
        if sub.startswith("/containers/") and method == "DELETE":
            self.bodies.setdefault("deleted", []).append((sub, dict(request.url.params)))
            target = sub.split("/")[2]
            if target in self.containers or target == "f" * 64:
                self.containers.clear() if target == "f" * 64 else self.containers.pop(target)
                return httpx.Response(204)
            return httpx.Response(404, json={"message": "No such container"})
        if sub.startswith("/volumes/") and method == "DELETE":
            self.bodies.setdefault("deleted", []).append((sub, {}))
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "unknown docker path"})

    def _set_state(self, state: str) -> None:
        for c in self.containers.values():
            c["state"] = state


class CreatingPortainer:
    """The fake Portainer of stage 4 plus the stack creation of stage 10."""

    def __init__(self) -> None:
        self.fake = FakePortainer.with_node()
        self.created: list[dict[str, Any]] = []
        self.conflict = False
        # Statuses the created stack reports on each read (the last one stays): Portainer
        # 2.45 answers the create while it still deploys (3), then active (1) or failed (4).
        self.deploy_states: list[int] = []
        self.status_reads = 0
        self.read_error = False  # reads of the created stack answer HTTP 500
        self.create_error = False  # the create is done, but its answer is HTTP 500
        # The create reaches Portainer, which has not stored the stack yet, and its answer is
        # lost (connection error).
        self.create_lost = False
        # A refused create (409) finds the stack of an earlier lost create stored meanwhile.
        self.store_on_conflict = False
        self.posts = 0  # create requests received
        self.deleted: list[int] = []  # stacks deleted (phase 2)
        self.delete_error = False  # deletes answer HTTP 500

    def transport(self, _access: Any = None) -> Any:
        return httpx.MockTransport(self.handle)

    def handle(self, request: Any) -> Any:
        if request.method == "DELETE" and request.url.path.startswith("/api/stacks/"):
            if self.fake.down:
                raise httpx.ConnectError("refused", request=request)
            if self.delete_error:
                return httpx.Response(500, json={"message": "internal"})
            sid = int(request.url.path.rsplit("/", 1)[1])
            before = len(self.fake.stacks)
            self.fake.stacks = [s for s in self.fake.stacks if s["Id"] != sid]
            if len(self.fake.stacks) == before:
                return httpx.Response(404, json={"message": "not found"})
            self.deleted.append(sid)
            return httpx.Response(204)
        if request.method == "POST" and request.url.path == "/api/stacks/create/standalone/string":
            self.posts += 1
            if self.fake.down or self.create_lost:
                raise httpx.ConnectError("refused", request=request)
            if self.conflict:
                if self.store_on_conflict:
                    body = json.loads(request.content)
                    eid = int(request.url.params["endpointId"])
                    self.fake.stacks.append(stack_record(77, body["name"], eid))
                return httpx.Response(409, json={"message": "name already used"})
            body = json.loads(request.content)
            eid = int(request.url.params["endpointId"])
            self.created.append({**body, "endpoint": eid})
            record = stack_record(77, body["name"], eid)
            if self.deploy_states:
                record["Status"] = self.deploy_states[0]
            self.fake.stacks.append(record)
            if self.create_error:
                return httpx.Response(500, json={"message": "internal"})
            return httpx.Response(200, json={"Id": 77, "Name": body["name"], "Status": 3})
        if request.method == "GET" and request.url.path == "/api/stacks/77":
            self.status_reads += 1
            if self.read_error:
                return httpx.Response(500, json={"message": "internal"})
            for record in self.fake.stacks:
                if record["Id"] == 77 and self.deploy_states:
                    record["Status"] = self.deploy_states.pop(0)
                    if not self.deploy_states:
                        self.deploy_states.append(record["Status"])
        return self.fake.handle(request)


WEBHOOK = "test-only-webhook-0001"


def git_stack(
    sid: int,
    name: str,
    endpoint_id: int,
    *,
    version: str = "2.45.5",
    webhook: str | None = WEBHOOK,
    interval: str | None = None,
    login: bool = True,
) -> dict[str, Any]:
    """A stack made from Git with automatic updates."""
    git = {**GIT_2_39, "URL": "https://git.example.test/team/app.git"}
    git["Authentication"] = (
        {"Username": "deploy", "Password": "", "AuthorizationType": 1, "GitCredentialID": 0}
        if login
        else None
    )
    record = stack_record(sid, name, endpoint_id, version=version, git=git)
    record["AutoUpdate"] = {
        "Interval": interval or "",
        "Webhook": webhook or "",
        "JobID": "15" if interval else "",
        "ForceUpdate": False,
        "ForcePullImage": True,
    }
    if version.startswith("2.45"):
        record["GitSourceId"] = 9
    record["ResourceControl"] = {"UserAccesses": [{"UserId": 2}], "AdministratorsOnly": False}
    return record


class MovingPortainer(CreatingPortainer):
    """Adds the calls that act on a stack that exists, as observed in
    ``spikes/phase2/portainer`` (A1-A4, B1-B5) and read in ``stack_associate.go``,
    ``stack_start.go``, ``stack_update_git.go`` and ``webhook_invoke.go`` of 2.39.9 and 2.45.5;
    checked against both by ``tests/e2e/routes.py``.

    ``running`` holds the environments where a stack's containers run. What must never be asked
    is written to ``violations``; the fixtures fail the test on any."""

    def __init__(self, version: str = "2.45.5") -> None:
        super().__init__()
        self.fake = FakePortainer.with_node(version)
        self.running: set[tuple[int, int]] = set()
        self.violations: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        """Every write on a stack: what (``git``, ``associate``, ``start``) and its values."""
        self.source_interval: str | None = None
        """The polling of the Git source (2.44 and later)."""
        self.git_status = 200
        self.associate_status = 200
        self.associate_lost = False
        """The next associate is done, and its answer lost."""
        self.start = "ok"
        """``ok``; ``fail`` (compose up fails: HTTP 500, half-made containers); ``refused`` (no
        connection); ``late`` (no answer; the start goes on until :meth:`end_start`);
        ``proxy`` (as ``late``, with a 504 of a proxy); ``conflict`` (its checks refuse)."""
        self.pending: dict[str, Any] | None = None
        self.on_start: Any = lambda _endpoint: None

    @property
    def new_line(self) -> bool:
        return self.fake.version.startswith("2.45")

    def record(self, sid: int) -> dict[str, Any] | None:
        return next((s for s in self.fake.stacks if s["Id"] == sid), None)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    # --- what Portainer does by itself ---

    def webhook(self, hook: str = WEBHOOK) -> int:
        """``POST /api/stacks/webhooks/{id}``: it ignores the record's status (S8)."""
        for s in self.fake.stacks:
            if (s.get("AutoUpdate") or {}).get("Webhook") == hook:
                if self.new_line and s["Status"] == 3:
                    return 409  # "Stack deployment is already in progress"
                self._run(s)
                return 204
        return 404

    def poll(self) -> None:
        """The polling: 2.39 by the stack's own interval, 2.45 by the source's, and only for an
        active record (B3)."""
        for s in self.fake.stacks:
            interval = (
                self.source_interval if self.new_line else (s["AutoUpdate"] or {}).get("Interval")
            )
            if interval and s["GitConfig"] and (not self.new_line or s["Status"] == 1):
                self._run(s)

    def _run(self, record: dict[str, Any]) -> None:
        self.running.add((record["Id"], record["EndpointId"]))
        self.on_start(record["EndpointId"])

    def end_start(self, ok: bool = True) -> None:
        """The start under way ends and writes the record it had read (A4)."""
        assert self.pending is not None
        held, self.pending = self.pending, None
        record = self.record(held["Id"])
        assert record is not None
        record["EndpointId"] = held["EndpointId"]
        if ok:
            record["Status"] = 1
            self._run(record)
        elif self.new_line:
            record["Status"] = 4

    # --- the API ---

    def handle(self, request: Any) -> Any:
        parts = request.url.path.strip("/").split("/")
        if parts[:2] != ["api", "stacks"] or len(parts) < 3 or not parts[2].isdigit():
            return super().handle(request)
        record = self.record(int(parts[2]))
        what = parts[3] if len(parts) > 3 else ""
        if request.method == "DELETE" and record is not None:
            if int(request.url.params["endpointId"]) != record["EndpointId"]:
                self.violations.append("DELETE with another environment (B5)")
            return super().handle(request)
        if request.method == "GET" and not what and record is not None and self.new_line:
            shown = dict(record)
            if self.source_interval and record["GitConfig"]:
                shown["AutoUpdate"] = {
                    **(record["AutoUpdate"] or {"Webhook": ""}),
                    "Interval": self.source_interval,
                }
            if not self.fake.down and not (self.read_error and record["Id"] == 77):
                self.fake.requests.append(("GET", request.url.path))
                return httpx.Response(200, json=shown)
        if (request.method, what) not in (("PUT", "associate"), ("POST", "start"), ("POST", "git")):
            return super().handle(request)
        self.fake.requests.append((request.method, request.url.path))
        if self.fake.down:
            raise httpx.ConnectError("refused", request=request)
        if record is None:
            return httpx.Response(404, json={"message": "not found"})
        return getattr(self, f"_{what}")(request, record)

    def _associate(self, request: Any, record: dict[str, Any]) -> Any:
        to = int(request.url.params["endpointId"])
        running = request.url.params["orphanedRunning"] == "true"
        self.calls.append(("associate", {"to": to, "running": running}))
        if self.pending is not None:
            self.violations.append("associate while a start runs (A4)")
        if self.associate_status != 200:
            return httpx.Response(self.associate_status, json={"message": "internal"})
        if to not in {e["Id"] for e in self.fake.endpoints}:
            self.violations.append("associate with an unknown environment")
            return httpx.Response(404, json={"message": "no environment"})
        record["EndpointId"] = to
        record["Status"] = 1 if running else 2
        # The user of the API key becomes the author, and who changed it last is forgotten.
        record.update(CreatedBy="api-example", CreationDate=2, UpdateDate=0, UpdatedBy="")
        if self.associate_lost:
            self.associate_lost = False
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json=record)

    def _start(self, request: Any, record: dict[str, Any]) -> Any:
        where = int(request.url.params["endpointId"])
        self.calls.append(("start", {"on": where}))
        if self.start == "refused":
            raise httpx.ConnectError("refused", request=request)
        if where != record["EndpointId"]:
            self.violations.append("start on another environment than the record's")
        if any(sid == record["Id"] for sid, _ in self.running):
            self.violations.append("start while the stack runs")
        if record["Status"] == 1 or (self.new_line and record["Status"] in (3, 4)):
            code = 409 if self.new_line else 400
            return httpx.Response(code, json={"message": "no", "details": "x"})
        if self.start == "conflict":
            return httpx.Response(409, json={"message": "already running", "details": "x"})
        if self.start in ("late", "proxy"):
            self.pending = {"Id": record["Id"], "EndpointId": where}
            if self.start == "proxy":
                return httpx.Response(504, text="<html>gateway timeout</html>")
            raise httpx.ReadTimeout("no answer", request=request)
        if self.start in ("fail", "denied"):
            if self.new_line:
                record["Status"] = 4
            details = "Error error from registry: denied" if self.start == "denied" else "x"
            return httpx.Response(500, json={"message": "Unable to start", "details": details})
        record["Status"] = 1
        self._run(record)
        return httpx.Response(200, json=record)

    def _git(self, request: Any, record: dict[str, Any]) -> Any:
        body = json.loads(request.content)
        self.calls.append(("git", {k: body.get(k) for k in ("AutoUpdate", "SourceID")}))
        if self.git_status != 200:
            return httpx.Response(self.git_status, json={"message": "Unable to fetch"})
        record["AutoUpdate"] = body["AutoUpdate"]
        record["Env"] = body.get("Env") or []
        git = record["GitConfig"]
        git["ReferenceName"] = body.get("RepositoryReferenceName") or ""
        if not body.get("SourceID"):
            git["TLSSkipVerify"] = bool(body.get("TLSSkipVerify"))
            git["Authentication"] = (
                {
                    "Username": body.get("RepositoryUsername") or "",
                    "Password": "",
                    # 2.45 knows one kind of login only.
                    "AuthorizationType": 0
                    if self.new_line
                    else body.get("RepositoryAuthorizationType") or 0,
                    "GitCredentialID": 0,
                }
                if body.get("RepositoryAuthentication")
                else None
            )
        return httpx.Response(200, json=record)
