"""A fake Portainer API for tests (``httpx2.MockTransport``), with the response field sets seen
on Portainer CE 2.45.5 and 2.39.9 (``spikes/stage4/REPORT.md`` K3, K9, K10). Every value is
invented; ``EdgeKey`` and ``AzureCredentials`` carry planted values that must never leave the
client."""

import json
from dataclasses import dataclass, field
from typing import Any

import httpx2 as httpx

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
        "Status": status,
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


@dataclass
class FakePortainer:
    version: str = "2.45.5"
    endpoints: list[dict[str, Any]] = field(default_factory=list)
    engine_ids: dict[int, str] = field(default_factory=dict)
    stacks: list[dict[str, Any]] = field(default_factory=list)
    files: dict[int, str] = field(default_factory=dict)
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

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if request.headers.get("X-API-Key") != self.key:
            return httpx.Response(401, json={"message": "Unauthorized"})
        method = request.method
        if path == "/api/status":
            return httpx.Response(200, json={"Version": self.version, "InstanceID": "x"})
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
