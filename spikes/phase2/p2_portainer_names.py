"""Phase 2 spike: Portainer behaviour a migration relies on.

N1: one Portainer instance, two environments (two Docker engines): can a standalone string stack
    be created on environment B with the name of a stack that already exists on environment A?
N2: a stack whose containers were stopped with the Docker API (as the agent stops them, not with
    Portainer's stop): does Portainer's DELETE work, and does it keep or remove named volumes?
N3: the stack's Status as Portainer lists it after a Docker-level stop.

Usage: python3 p2_portainer_names.py <base-url> <engine-a-url> <engine-b-url>.
All names and values are invented test data.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE, ENGINE_A, ENGINE_B = sys.argv[1], sys.argv[2], sys.argv[3]
ADMIN_PW = "test-only-admin-pw-123"
NAME = "fwp2name"


def call(method, path, body=None, headers=None, form=None):
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if form is not None:
        b = "----fwtest"
        parts = [
            f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
            for k, v in form.items()
        ]
        data = ("".join(parts) + f"--{b}--\r\n").encode()
        h["Content-Type"] = f"multipart/form-data; boundary={b}"
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw)
            except ValueError:
                return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


for _ in range(60):
    try:
        if call("GET", "/api/status")[0] == 200:
            break
    except Exception:
        pass
    time.sleep(1)
st, ver = call("GET", "/api/status")
print("portainer", ver.get("Version"))
setup = {"X-Setup-Token": os.environ["SETUP_TOKEN"]} if os.environ.get("SETUP_TOKEN") else {}
call("POST", "/api/users/admin/init", {"Username": "admin", "Password": ADMIN_PW}, setup)
st, tok = call("POST", "/api/auth", {"Username": "admin", "Password": ADMIN_PW})
jwt = {"Authorization": "Bearer " + tok["jwt"]}
st, k = call("POST", "/api/users/1/tokens", {"password": ADMIN_PW, "description": "fw-p2"}, jwt)
K = {"X-API-Key": k["rawAPIKey"]}

eids = []
for label, url in (("node-example-a", ENGINE_A), ("node-example-b", ENGINE_B)):
    st, ep = call(
        "POST",
        "/api/endpoints",
        headers=K,
        form={"Name": label, "EndpointCreationType": "1", "URL": url},
    )
    print(f"environment {label}: HTTP {st}")
    eids.append(ep["Id"])
EA, EB = eids

compose = (
    "services:\n  app:\n    image: alpine:3.22\n    command: [\"sleep\", \"3600\"]\n"
    "    volumes:\n      - appdata:/data\nvolumes:\n  appdata: {}\n"
)


def containers(eid):
    st, cs = call("GET", f"/api/endpoints/{eid}/docker/containers/json?all=1", headers=K)
    return [
        (c["Names"][0].lstrip("/"), c["State"])
        for c in cs
        if c["Labels"].get("com.docker.compose.project") == NAME
    ]


def volumes(eid):
    st, vs = call("GET", f"/api/endpoints/{eid}/docker/volumes", headers=K)
    return sorted(v["Name"] for v in (vs.get("Volumes") or []) if v["Name"].startswith(NAME))


def wait_running(eid):
    for _ in range(90):
        if containers(eid) and all(s == "running" for _, s in containers(eid)):
            return True
        time.sleep(1)
    return False


def create(eid):
    return call(
        "POST",
        f"/api/stacks/create/standalone/string?endpointId={eid}",
        {"Name": NAME, "StackFileContent": compose, "Env": []},
        K,
    )


st, sa = create(EA)
print(f"N1 create '{NAME}' on A: HTTP {st}")
SA = sa["Id"]
print("   A running:", wait_running(EA), containers(EA))

st, sb = create(EB)
print(f"N1 create same name on B while A's stack exists and runs: HTTP {st}")
if st != 200:
    print("   body:", sb)
SB = sb.get("Id") if isinstance(sb, dict) else None
if SB:
    print("   B running:", wait_running(EB), containers(EB))

# Stop A's containers with the Docker API, as the agent does (not Portainer's stop).
for name, _ in containers(EA):
    call("POST", f"/api/endpoints/{EA}/docker/containers/{name}/stop", headers=K)
time.sleep(2)
print("N2 A after Docker-level stop:", containers(EA), "volumes:", volumes(EA))
st, s = call("GET", f"/api/stacks/{SA}", headers=K)
print(f"N3 A Status after Docker-level stop: {s.get('Status')} (1 active, 2 inactive)")

if not SB:
    st, sb = create(EB)
    print(f"N1b create same name on B after A's containers were stopped: HTTP {st}")
    if st != 200:
        print("   body:", sb)
    SB = sb.get("Id") if isinstance(sb, dict) else None
    if SB:
        print("   B running:", wait_running(EB), containers(EB))

st, _ = call("DELETE", f"/api/stacks/{SA}?endpointId={EA}", headers=K)
time.sleep(3)
print(f"N2 DELETE stack A: HTTP {st}; containers left: {containers(EA)}; volumes left: {volumes(EA)}")
st, all_stacks = call("GET", "/api/stacks", headers=K)
print("   stacks listed after delete:", [(x["Name"], x["EndpointId"]) for x in all_stacks])
if SB:
    print("   B still running:", containers(EB))
    call("DELETE", f"/api/stacks/{SB}?endpointId={EB}", headers=K)
