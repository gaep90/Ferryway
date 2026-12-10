"""C5: Portainer API read file / stop / start / delete a standalone Compose stack.
E3: install an agent-like container through the Portainer Docker proxy.
Usage: python3 c5_e3_portainer.py <base-url>. All names/values are invented test data."""
import json, os, sys, time, urllib.request, urllib.error

BASE = sys.argv[1]
ADMIN_PW = "test-only-admin-pw-123"
FAILED = 0

def call(method, path, body=None, headers=None, form=None):
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    if form is not None:
        b = "----fwtest"; parts = []
        for k, v in form.items():
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n')
        data = ("".join(parts) + f"--{b}--\r\n").encode(); h["Content-Type"] = f"multipart/form-data; boundary={b}"
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            try: return r.status, json.loads(raw)
            except ValueError: return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:200]

def check(ok, msg):
    global FAILED
    print(("PASS: " if ok else "FAIL: ") + msg)
    if not ok: FAILED = 1

for _ in range(30):
    try:
        if call("GET", "/api/status")[0] == 200: break
    except Exception: pass
    time.sleep(1)
st, ver = call("GET", "/api/status"); print("portainer", ver.get("Version"))
setup = {"X-Setup-Token": os.environ["SETUP_TOKEN"]} if os.environ.get("SETUP_TOKEN") else {}
st, _ = call("POST", "/api/users/admin/init", {"Username": "admin", "Password": ADMIN_PW}, setup)
check(st == 200, f"admin init (setup token header: {bool(setup)}) ({st})")
st, tok = call("POST", "/api/auth", {"Username": "admin", "Password": ADMIN_PW})
print("auth", st, tok if st != 200 else "ok")
jwt = {"Authorization": "Bearer " + tok["jwt"]}
st, k = call("POST", "/api/users/1/tokens", {"password": ADMIN_PW, "description": "fw-test"}, jwt)
check(st in (200, 201), f"API key created ({st})")
K = {"X-API-Key": k["rawAPIKey"]}
st, ep = call("POST", "/api/endpoints", headers=K, form={"Name": "local-test", "EndpointCreationType": "1"})
check(st == 200, f"local environment created ({st})"); EID = ep["Id"]
st, info = call("GET", f"/api/endpoints/{EID}/docker/info", headers=K)
check(st == 200 and info.get("ID"), "engine ID readable via Docker proxy (node matching)")
compose = "services:\n  app:\n    image: busybox:1.37\n    command: [\"sleep\", \"3600\"]\n    environment:\n      MODE: ${MODE}\n"
st, stack = call("POST", f"/api/stacks/create/standalone/string?endpointId={EID}",
                 {"Name": "fwc5", "StackFileContent": compose, "Env": [{"name": "MODE", "value": "demo"}]}, K)
check(st == 200, f"create stack via /api/stacks/create/standalone/string ({st})"); SID = stack["Id"]
st, stacks = call("GET", "/api/stacks", headers=K)
check(st == 200 and any(s["Id"] == SID for s in stacks), "list stacks")
s = [s for s in stacks if s["Id"] == SID][0]
check(s.get("Env") == [{"name": "MODE", "value": "demo"}], "stack env returned by list")
st, f = call("GET", f"/api/stacks/{SID}/file", headers=K)
check(st == 200 and f.get("StackFileContent") == compose, "read stack file GET /api/stacks/{id}/file")
def running():
    st, cs = call("GET", f"/api/endpoints/{EID}/docker/containers/json?all=1", headers=K)
    return [c["State"] for c in cs if c["Labels"].get("com.docker.compose.project") == "fwc5"]
for i in range(60):  # 2.45+: deployment is asynchronous, stop answers 409 while in progress
    st, b = call("POST", f"/api/stacks/{SID}/stop?endpointId={EID}", headers=K)
    if st != 409: break
    time.sleep(1)
print(f"  stop accepted after ~{i}s of waiting"); time.sleep(2)
if st != 200: print("  stop body:", b)
after = running()
check(st == 200 and all(x != "running" for x in after), f"stop stack ({st}); containers after stop: {after or 'removed'}")
st, b = call("POST", f"/api/stacks/{SID}/start?endpointId={EID}", headers=K)
for i in range(60):
    if running() == ["running"]: break
    time.sleep(1)
if st != 200: print("  start body:", b)
check(st == 200 and running() == ["running"], f"start stack ({st}) states={running()}")
st, _ = call("DELETE", f"/api/stacks/{SID}?endpointId={EID}", headers=K); time.sleep(2)
check(st == 204 and running() == [], f"delete stack ({st}) containers={running()}")
# E3: agent-like container via Docker proxy
st, _ = call("POST", f"/api/endpoints/{EID}/docker/images/create?fromImage=busybox&tag=1.37", headers=K)
check(st == 200, f"pull image via proxy ({st})")
spec = {"Image": "busybox:1.37", "Cmd": ["sleep", "3600"],
        "Env": ["FW_CENTRAL_URL=https://central.example.test:8443", "FW_ENROLL_TOKEN=invented-token"],
        "Labels": {"io.ferryway.role": "agent"},
        "HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock", "fw-agent-state:/state"],
                       "RestartPolicy": {"Name": "unless-stopped"}, "ReadonlyRootfs": True}}
st, c = call("POST", f"/api/endpoints/{EID}/docker/containers/create?name=fw-s0-agent", spec, K)
check(st == 201, f"create agent container via proxy ({st})")
st, _ = call("POST", f"/api/endpoints/{EID}/docker/containers/{c['Id']}/start", headers=K)
check(st == 204, f"start agent container ({st})")
st, ins = call("GET", f"/api/endpoints/{EID}/docker/containers/{c['Id']}/json", headers=K)
check(ins["State"]["Running"] and ins["HostConfig"]["ReadonlyRootfs"], "agent running, read-only rootfs, socket bind kept")
call("DELETE", f"/api/endpoints/{EID}/docker/containers/{c['Id']}?force=true&v=true", headers=K)
call("DELETE", f"/api/endpoints/{EID}/docker/volumes/fw-agent-state", headers=K)
sys.exit(FAILED)
