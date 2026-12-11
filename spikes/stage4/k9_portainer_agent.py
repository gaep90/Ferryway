"""K9: Portainer agent-type environment next to a local-socket one (Q1, Q2, Q6 of the stage 4 design).
Usage: python3 k9_portainer_agent.py <portainer url> <agent url> <node docker url> <out prefix>
Env: SETUP_TOKEN, HOST_ENGINE_ID (compared, never printed), DIGEST_REF (image@sha256:...).
Only fw-s4-* objects are printed; the API key and engine IDs never are. Invented values only."""
import json, os, sys, time, urllib.parse, urllib.request, urllib.error

BASE, AGENT_URL, NODE, OUT = sys.argv[1:5]
ADMIN_PW = "test-only-admin-pw-123"
FAILED = 0


def call(method, path, body=None, headers=None, form=None, base=None, raw=False, empty=False):
    h = dict(headers or {}); data = b"" if empty else None   # empty: send "Content-Length: 0"
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    if form is not None:
        b = "----fws4"; parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in form.items()]
        data = ("".join(parts) + f"--{b}--\r\n").encode(); h["Content-Type"] = f"multipart/form-data; boundary={b}"
    req = urllib.request.Request((base or BASE) + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            b = r.read()
            if raw: return r.status, b
            try: return r.status, json.loads(b)
            except ValueError: return r.status, b
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


def check(ok, msg):
    global FAILED
    print(("PASS: " if ok else "FAIL: ") + msg)
    FAILED |= 0 if ok else 1


def keyset(o, p=""):
    out = set()
    if isinstance(o, dict):
        for k, v in o.items():
            n = "*" if p.rstrip(".").rsplit(".", 1)[-1] in ("Labels", "Networks", "Options", "Ports", "ExposedPorts", "Volumes", "PortBindings", "DriverOpts") else k
            out.add(p + n); out |= keyset(v, p + n + ".") if p.count(".") < 3 else set()
    elif isinstance(o, list):
        for x in o: out |= keyset(x, p[:-1] + "[].") if p else keyset(x, "[].")
    return out


for _ in range(90):
    try:
        if call("GET", "/api/status")[0] == 200: break
    except Exception: pass
    time.sleep(1)
st, ver = call("GET", "/api/status"); print("portainer", ver.get("Version"))
setup = {"X-Setup-Token": os.environ["SETUP_TOKEN"]} if os.environ.get("SETUP_TOKEN") else {}
st, _ = call("POST", "/api/users/admin/init", {"Username": "admin", "Password": ADMIN_PW}, setup)
check(st == 200, f"admin init ({st})")
st, tok = call("POST", "/api/auth", {"Username": "admin", "Password": ADMIN_PW})
st, k = call("POST", "/api/users/1/tokens", {"password": ADMIN_PW, "description": "fw-s4-test"}, {"Authorization": "Bearer " + tok["jwt"]})
K = {"X-API-Key": k["rawAPIKey"]}

# --- environments
st, loc = call("POST", "/api/endpoints", headers=K, form={"Name": "fw-s4-local", "EndpointCreationType": "1"})
check(st == 200, f"local environment created ({st})")
agent_form = {"Name": "fw-s4-agent", "EndpointCreationType": "2", "URL": AGENT_URL, "TLS": "true",
              "TLSSkipVerify": "true", "TLSSkipClientVerify": "true"}
st, ag = call("POST", "/api/endpoints", headers=K, form=agent_form)
check(st == 200, f"agent environment created, EndpointCreationType 2, TLS with skip-verify ({st} {'' if st == 200 else ag})")
agent_form2 = dict(agent_form, Name="fw-s4-agent-dup")
st, ag2 = call("POST", "/api/endpoints", headers=K, form=agent_form2)
print(f"  second environment on the same agent URL: HTTP {st} {'' if st == 200 else ag2}")
for en, extra in (("fw-s4-edge", {}), ("fw-s4-edge-docker", {"ContainerEngine": "docker"})):
    st, edge = call("POST", "/api/endpoints", headers=K, form={"Name": en, "EndpointCreationType": "4", "URL": BASE, **extra})
    print(f"  edge environment {en} {extra} (no edge agent started): HTTP {st} {'' if st == 200 else edge}")
LID, AID = loc["Id"], ag["Id"]
envs = {"local": LID, "agent": AID}
if isinstance(ag2, dict) and ag2.get("Id"): envs["agent-dup"] = ag2["Id"]

st, eps = call("GET", "/api/endpoints", headers=K)
check(st == 200 and isinstance(eps, list), "GET /api/endpoints")
allkeys = set()
for e in eps:
    if not e["Name"].startswith("fw-s4-"): continue
    allkeys |= set(e.keys())
    print(f"  endpoint {e['Name']}: Type={e['Type']} URL scheme={e.get('URL', '').split(':')[0] or '-'} Status={e.get('Status')} "
          f"TLS={ (e.get('TLSConfig') or {}).get('TLS') } TLSSkipVerify={(e.get('TLSConfig') or {}).get('TLSSkipVerify')} "
          f"Agent.Version={(e.get('Agent') or {}).get('Version', '-')} EdgeKey set={bool(e.get('EdgeKey'))} "
          f"Snapshots={len(e.get('Snapshots') or [])}")
with open(OUT + "-endpoint-keys.txt", "w") as f: f.write("\n".join(sorted(allkeys)) + "\n")
print(f"  GET /api/endpoints item keys ({len(allkeys)}) written to {os.path.basename(OUT)}-endpoint-keys.txt")
byname = {e["Name"]: e for e in eps}
check(byname["fw-s4-local"]["Type"] == 1 and byname["fw-s4-agent"]["Type"] == 2, "Type: local socket = 1, agent = 2")
for en in ("fw-s4-edge", "fw-s4-edge-docker"):
    if en in byname:
        print(f"  {en}: Type={byname[en]['Type']} ContainerEngine={byname[en].get('ContainerEngine')!r} (no edge agent connected)")
        call("DELETE", f"/api/endpoints/{byname[en]['Id']}", headers=K)

# --- Docker proxy calls on each environment
node_info = call("GET", "/info", base=NODE)[1]
expect = {"local": os.environ.get("HOST_ENGINE_ID", ""), "agent": node_info["ID"], "agent-dup": node_info["ID"]}
for name, eid in envs.items():
    st, info = call("GET", f"/api/endpoints/{eid}/docker/info", headers=K)
    check(st == 200 and info.get("ID") == expect[name] and info.get("ID"), f"{name}: docker/info ID equals the engine's own ID")
    st, v = call("GET", f"/api/endpoints/{eid}/docker/version", headers=K)
    print(f"  {name}: docker/version Version={v.get('Version')} ApiVersion={v.get('ApiVersion')}")
    st, v48 = call("GET", f"/api/endpoints/{eid}/docker/v1.48/version", headers=K)
    print(f"  {name}: versioned path docker/v1.48/version -> HTTP {st}")

# Proxy answers vs the engine's own answers (agent environment, fw-s4 objects only)
def fw(items, key="Names"):
    return [x for x in items if (x[key][0] if key == "Names" else x[key]).lstrip("/").startswith("fw-s4-")]
for path, key in (("/containers/json?all=1", "Names"), ("/networks", "Name"), ("/images/json", None)):
    _, direct = call("GET", path, base=NODE)
    _, prox = call("GET", f"/api/endpoints/{AID}/docker{path}", headers=K)
    if key: direct, prox = fw(direct, key), fw(prox, key)
    kd, kp = keyset(direct), keyset(prox)
    print(f"  agent proxy {path}: items direct={len(direct)} proxy={len(prox)}; key sets compared: only via proxy={sorted(kp - kd)}; only direct={sorted(kd - kp)}")
_, dv = call("GET", "/volumes", base=NODE); _, pv = call("GET", f"/api/endpoints/{AID}/docker/volumes", headers=K)
dv = [x for x in dv.get("Volumes") or [] if x["Name"].startswith("fw-s4-")]; pv = [x for x in pv.get("Volumes") or [] if x["Name"].startswith("fw-s4-")]
print(f"  agent proxy /volumes: items direct={len(dv)} proxy={len(pv)}; key sets compared: only via proxy={sorted(keyset(pv) - keyset(dv))}")
cid = fw(call("GET", "/containers/json?all=1", base=NODE)[1])[0]["Id"]
_, d1 = call("GET", f"/containers/{cid}/json", base=NODE); _, p1 = call("GET", f"/api/endpoints/{AID}/docker/containers/{cid}/json", headers=K)
check(json.dumps(d1, sort_keys=True) == json.dumps(p1, sort_keys=True), "agent proxy: container inspect identical to the engine's answer")

# --- Pull by digest (image not present on either engine before)
ref = os.environ["DIGEST_REF"]; repo, digest = ref.split("@")
for name, eid in (("local", LID), ("agent", AID)):
    for form, q in (("fromImage=<repo>@<digest>", f"fromImage={urllib.parse.quote(ref)}"),
                    ("fromImage=<repo>&tag=<digest>", f"fromImage={repo}&tag={urllib.parse.quote(digest)}")):
        st, body = call("POST", f"/api/endpoints/{eid}/docker/images/create?{q}", headers=K, raw=True)
        err = [l for l in body.decode(errors="replace").splitlines() if '"error' in l]
        _, imgs = call("GET", f"/api/endpoints/{eid}/docker/images/json", headers=K)
        have = any(any(d.endswith(digest) for d in (i.get("RepoDigests") or [])) for i in imgs)
        check(st == 200 and not err and have, f"{name}: pull by digest, {form} (HTTP {st}, stream errors={len(err)}, present={have})")
        st2, _ = call("DELETE", f"/api/endpoints/{eid}/docker/images/{urllib.parse.quote(ref, safe='')}", headers=K)
        print(f"    remove {repo}@<digest>: HTTP {st2}")
st, body = call("POST", f"/api/endpoints/{AID}/docker/images/create?fromImage={repo}&tag=sha256%3A{'0' * 64}", headers=K, raw=True)
print(f"  agent: pull of a non-existent digest: HTTP {st}, error in stream={'error' in body.decode(errors='replace')}")

# --- Agent-like container through the proxy
spec = {"Image": "busybox:1.37", "Cmd": ["sh", "-c", "grep -E '^(CapEff|NoNewPrivs)' /proc/self/status; sleep 3600"],
        "Env": ["FERRYWAY_CENTRAL_URL=https://central.example.test:8443", "FERRYWAY_ENROLL_TOKEN=test-only-token",
                "FERRYWAY_CA_FINGERPRINT=sha256:" + "ab" * 32],
        "Labels": {"io.ferryway.component": "agent"},
        "HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock", "fw-s4-k9-state:/state"],
                       "RestartPolicy": {"Name": "unless-stopped"}, "ReadonlyRootfs": True,
                       "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"]}}
for name, eid in (("local", LID), ("agent", AID)):
    P = f"/api/endpoints/{eid}/docker"
    st, c = call("POST", f"{P}/containers/create?name=fw-s4-k9-agentlike", spec, K)
    check(st in (200, 201), f"{name}: create with socket bind, CapDrop, SecurityOpt, ReadonlyRootfs ({st})")
    st, sb = call("POST", f"{P}/containers/{c['Id']}/start", headers=K)   # no body, no Content-Length
    print(f"    start without a request body (no Content-Length header): HTTP {st}{'' if st == 204 else ' ' + str(sb)[:160]}")
    if st != 204:
        st, sb = call("POST", f"{P}/containers/{c['Id']}/start", headers=K, empty=True)
        print(f"    start with Content-Length: 0: HTTP {st}")
    if st != 204:
        st, sb = call("POST", f"{P}/containers/{c['Id']}/restart?t=0", headers=K)
        print(f"    restart of the created container instead of start: HTTP {st}")
    check(st == 204, f"{name}: container started ({st}{'' if st == 204 else ' ' + str(sb)[:200]})")
    time.sleep(2)
    st, ins = call("GET", f"{P}/containers/{c['Id']}/json", headers=K)
    hc = ins["HostConfig"]
    check(hc["CapDrop"] == ["ALL"] and hc["SecurityOpt"] == ["no-new-privileges"] and hc["ReadonlyRootfs"] is True
          and hc["Binds"] == spec["HostConfig"]["Binds"] and hc["RestartPolicy"]["Name"] == "unless-stopped",
          f"{name}: inspect returns CapDrop, SecurityOpt, ReadonlyRootfs, Binds, RestartPolicy as sent")
    extra = sorted(set(ins["Config"]["Labels"]) - {"io.ferryway.component"})
    print(f"    labels besides ours: {extra}; compose labels: {[l for l in extra if l.startswith('com.docker.compose')]}")
    st, logs = call("GET", f"{P}/containers/{c['Id']}/logs?stdout=1&stderr=1", headers=K, raw=True)
    txt = "".join(ch for ch in logs.decode(errors="replace") if ch.isprintable() or ch in "\n\t")
    capeff = [l.split()[-1] for l in txt.splitlines() if "CapEff" in l]; nnp = [l.split()[-1] for l in txt.splitlines() if "NoNewPrivs" in l]
    check(capeff == ["0000000000000000"] and nnp == ["1"], f"{name}: inside: CapEff={capeff} NoNewPrivs={nnp}")
    st, _ = call("POST", f"{P}/containers/create?name=fw-s4-k9-agentlike", spec, K)
    check(st == 409, f"{name}: second create with the same name -> {st}")
    st, _ = call("DELETE", f"{P}/containers/{c['Id']}?force=true&v=true", headers=K)
    st2, _ = call("GET", f"{P}/containers/{c['Id']}/json", headers=K)
    check(st == 204 and st2 == 404, f"{name}: DELETE ?force=true&v=true removes the running container ({st}, then inspect {st2})")
    st, _ = call("GET", f"{P}/volumes/fw-s4-k9-state", headers=K)
    st2, _ = call("DELETE", f"{P}/volumes/fw-s4-k9-state", headers=K)
    print(f"    named volume after v=true: inspect {st} (kept), DELETE {st2}")

# --- Portainer stack on the agent environment
compose = "services:\n  app:\n    image: busybox:1.37\n    command: [\"sleep\", \"3600\"]\n"
st, stack = call("POST", f"/api/stacks/create/standalone/string?endpointId={AID}", {"Name": "fw-s4-k9", "StackFileContent": compose, "Env": []}, K)
check(st == 200, f"agent: create Portainer stack ({st})"); SID = stack["Id"]
for _ in range(90):
    _, cs = call("GET", f"/api/endpoints/{AID}/docker/containers/json?all=1", headers=K)
    cs = [x for x in cs if x["Labels"].get("com.docker.compose.project") == "fw-s4-k9"]
    if cs and cs[0]["State"] == "running": break
    time.sleep(1)
lab = cs[0]["Labels"]; _, s = call("GET", f"/api/stacks/{SID}", headers=K)
wd = lab.get("com.docker.compose.project.working_dir")
print(f"  agent stack: working_dir={wd} ProjectPath={s.get('ProjectPath')} EndpointId==agent={s.get('EndpointId') == AID} "
      f"compose version label={lab.get('com.docker.compose.version')!r}")
with open(OUT + "-agent-stack-workdir.txt", "w") as f: f.write(wd + "\n")
for _ in range(60):   # the shell script checks the node and Portainer's volume, then writes the go file
    if os.path.exists(OUT + "-go"): break
    time.sleep(1)
check(lab.get("com.docker.compose.project") == s["Name"] and s["EndpointId"] == AID and wd == s.get("ProjectPath"),
      "agent: three-part stack match (EndpointId, Name, working_dir == ProjectPath) holds")
for _ in range(60):
    st, _ = call("DELETE", f"/api/stacks/{SID}?endpointId={AID}", headers=K)
    if st != 409: break
    time.sleep(1)
print(f"  delete stack: {st}")
sys.exit(FAILED)
