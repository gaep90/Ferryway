"""K3: what a Portainer standalone stack looks like from Docker, and how to match it.
Usage: python3 k3_portainer.py <base-url> <out-prefix>. Setup token in env SETUP_TOKEN.
All names and values are invented test data; the API key is never printed."""
import json, os, subprocess, sys, time, urllib.parse, urllib.request, urllib.error

BASE, OUT = sys.argv[1], sys.argv[2]
ADMIN_PW = "test-only-admin-pw-123"
FAILED = 0

def call(method, path, body=None, headers=None, form=None):
    h = dict(headers or {}); data = None
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    if form is not None:
        b = "----fwprep"; parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in form.items()]
        data = ("".join(parts) + f"--{b}--\r\n").encode(); h["Content-Type"] = f"multipart/form-data; boundary={b}"
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            try: return r.status, json.loads(raw)
            except ValueError: return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]

def check(ok, msg):
    global FAILED
    print(("PASS: " if ok else "FAIL: ") + msg)
    if not ok: FAILED = 1

for _ in range(60):
    try:
        if call("GET", "/api/status")[0] == 200: break
    except Exception: pass
    time.sleep(1)
st, ver = call("GET", "/api/status"); print("portainer", ver.get("Version"))
setup = {"X-Setup-Token": os.environ["SETUP_TOKEN"]} if os.environ.get("SETUP_TOKEN") else {}
st, _ = call("POST", "/api/users/admin/init", {"Username": "admin", "Password": ADMIN_PW}, setup)
check(st == 200, f"admin init ({st})")
st, tok = call("POST", "/api/auth", {"Username": "admin", "Password": ADMIN_PW})
jwt = {"Authorization": "Bearer " + tok["jwt"]}
st, k = call("POST", "/api/users/1/tokens", {"password": ADMIN_PW, "description": "fwprep-test"}, jwt)
K = {"X-API-Key": k["rawAPIKey"]}
st, ep = call("POST", "/api/endpoints", headers=K, form={"Name": "fwprep-local", "EndpointCreationType": "1"})
check(st == 200, f"local environment created ({st})"); EID = ep["Id"]
print("endpoint id", EID)

def containers(project):
    st, cs = call("GET", f"/api/endpoints/{EID}/docker/containers/json?all=1", headers=K)
    return [c for c in cs if c["Labels"].get("com.docker.compose.project") == project]

compose = ("services:\n  app:\n    image: busybox:1.37\n    command: [\"sleep\", \"3600\"]\n"
           "    environment:\n      MODE: ${MODE}\n")
st, stack = call("POST", f"/api/stacks/create/standalone/string?endpointId={EID}",
                 {"Name": "fwprep-k3", "StackFileContent": compose, "Env": [{"name": "MODE", "value": "demo"}]}, K)
check(st == 200, f"create stack 'fwprep-k3' ({st})"); SID = stack["Id"]
for _ in range(90):
    cs = containers("fwprep-k3")
    if cs and cs[0]["State"] == "running": break
    time.sleep(1)
check(bool(cs) and cs[0]["State"] == "running", "stack container running")
st, ins = call("GET", f"/api/endpoints/{EID}/docker/containers/{cs[0]['Id']}/json", headers=K)
lab = ins["Config"]["Labels"]
print("  container name:", ins["Name"])
for k2 in sorted(lab): print(f"  label {k2}={lab[k2]}")
print("  container env MODE:", [e for e in ins["Config"]["Env"] if e.startswith("MODE=")])
st, stacks = call("GET", "/api/stacks", headers=K)
s = [x for x in stacks if x["Id"] == SID][0]
print("  GET /api/stacks item:"); print("   ", json.dumps(s, sort_keys=True))
with open(OUT + "-stack-keys.txt", "w") as f: f.write("\n".join(sorted(s.keys())) + "\n")
check(lab.get("com.docker.compose.project") == s["Name"], "label project == stack Name")
check(s["EndpointId"] == EID, f"stack EndpointId == environment id ({s['EndpointId']})")
wd = lab.get("com.docker.compose.project.working_dir", "")
print(f"  working_dir label={wd}  ProjectPath={s.get('ProjectPath')}  EntryPoint={s.get('EntryPoint')}")
check(wd == s.get("ProjectPath") or wd.startswith(str(s.get("ProjectPath"))), "working_dir label matches ProjectPath")
check(f"/compose/{SID}" in wd, f"working_dir contains /compose/<stack Id> ({SID})")
print("  path exists on host:", os.path.exists(wd), "(inside Portainer's /data volume otherwise)")
st, one = call("GET", f"/api/stacks/{SID}", headers=K)
check(st == 200 and one.get("Id") == SID, "GET /api/stacks/{id}")
# Filter by environment
st, flt = call("GET", "/api/stacks?filters=" + urllib.parse.quote(json.dumps({"EndpointID": EID})), headers=K)
check(st == 200 and any(x["Id"] == SID for x in flt), "GET /api/stacks?filters={EndpointID} works")
# Stack name with upper case
st, up = call("POST", f"/api/stacks/create/standalone/string?endpointId={EID}",
              {"Name": "fwprep-K3Upper", "StackFileContent": compose, "Env": [{"name": "MODE", "value": "demo"}]}, K)
print(f"  create stack 'fwprep-K3Upper': HTTP {st} {up if st != 200 else ''}")
UID = up["Id"] if st == 200 else None
if UID:
    for _ in range(60):
        st2, cs2 = call("GET", f"/api/endpoints/{EID}/docker/containers/json?all=1", headers=K)
        names = [c["Labels"].get("com.docker.compose.project") for c in cs2 if "k3upper" in c["Labels"].get("com.docker.compose.project", "").lower()]
        if names: break
        time.sleep(1)
    print(f"  upper-case stack: stored Name={up.get('Name')} container project label={names}")
# Same name twice
st, dup = call("POST", f"/api/stacks/create/standalone/string?endpointId={EID}",
               {"Name": "fwprep-k3", "StackFileContent": compose, "Env": []}, K)
print(f"  second stack named 'fwprep-k3' on same environment: HTTP {st} {dup if st != 200 else ''}")
# A Compose project started outside Portainer
ext = [x for x in stacks if x["Name"] == "fwprep-k3-ext"]
print("  external project fwprep-k3-ext in GET /api/stacks:", bool(ext))
check(not ext, "Compose project started outside Portainer is not in GET /api/stacks")
print("  files in Portainer's data volume (/data/compose):")
ls = subprocess.run(["docker", "run", "--rm", "--name", "fwprep-ls", "-v", "fwprep-portainer-data:/data:ro", "busybox:1.37",
                     "sh", "-c", "cd /data/compose && find . -type f | sort && echo '-- stack.env if any:' && cat */stack.env 2>/dev/null; true"],
                    capture_output=True, text=True)
print("".join("    " + l + "\n" for l in ls.stdout.splitlines()), end="")
for sid in [SID, UID]:
    if sid:
        for _ in range(60):
            st, _ = call("DELETE", f"/api/stacks/{sid}?endpointId={EID}", headers=K)
            if st != 409: break
            time.sleep(1)
        print(f"  delete stack {sid}: {st}")
sys.exit(FAILED)
