"""K10: Portainer git stacks and repository credentials (Q3 of the stage 4 design).
Usage: python3 k10_portainer_git.py <portainer url> <gitea url> <out prefix>
Env: SETUP_TOKEN. The git password is an invented test value; it is never printed, only searched
for in the raw bytes of every answer (True/False)."""
import base64, json, os, sys, time, urllib.parse, urllib.request, urllib.error

BASE, GITEA, OUT = sys.argv[1:4]
ADMIN_PW = "test-only-admin-pw-123"
GIT_USER, GIT_PW = "fwtest", "test-only-git-pw-4821"
REPO = "fw-s4-k10"
FAILED = 0


def call(method, url, body=None, headers=None, form=None):
    h = dict(headers or {}); data = None
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    if form is not None:
        b = "----fws4"; parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in form.items()]
        data = ("".join(parts) + f"--{b}--\r\n").encode(); h["Content-Type"] = f"multipart/form-data; boundary={b}"
    req = urllib.request.Request(url if url.startswith("http") else BASE + url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def js(b):
    try: return json.loads(b)
    except ValueError: return {}


def check(ok, msg):
    global FAILED
    print(("PASS: " if ok else "FAIL: ") + msg)
    FAILED |= 0 if ok else 1


def has_pw(b):
    return GIT_PW.encode() in b or urllib.parse.quote(GIT_PW).encode() in b or base64.b64encode(GIT_PW.encode()) in b


def describe_git(stack):
    g = stack.get("GitConfig")
    if not g: return "GitConfig=null"
    a = g.get("Authentication") or {}
    pw = a.get("Password")
    pwd = "absent" if "Password" not in a else ("empty" if not pw else ("PLANTED VALUE" if pw == GIT_PW else f"other non-empty ({len(pw)} chars)"))
    url = g.get("URL", "")
    return (f"GitConfig keys={sorted(g)}; Authentication={'null' if not g.get('Authentication') else sorted(a)}; "
            f"Password={pwd}; Username set={bool(a.get('Username'))}; URL has user-info={'@' in urllib.parse.urlsplit(url).netloc}")


# --- git server: private repository with one compose file
for _ in range(90):   # the CLI answers before the web server listens
    try:
        if call("GET", GITEA + "/api/v1/version")[0] == 200: break
    except Exception: pass
    time.sleep(1)
GA = {"Authorization": "Basic " + base64.b64encode(f"{GIT_USER}:{GIT_PW}".encode()).decode()}
st, _ = call("POST", GITEA + "/api/v1/user/repos", {"name": REPO, "private": True, "auto_init": True, "default_branch": "main"}, GA)
check(st == 201, f"gitea: private repository created ({st})")
compose = "services:\n  app:\n    image: busybox:1.37\n    command: [\"sleep\", \"3600\"]\n"
st, _ = call("POST", GITEA + f"/api/v1/repos/{GIT_USER}/{REPO}/contents/docker-compose.yml",
             {"content": base64.b64encode(compose.encode()).decode(), "message": "add compose file", "branch": "main"}, GA)
check(st == 201, f"gitea: compose file pushed ({st})")
st, _ = call("GET", GITEA + f"/{GIT_USER}/{REPO}.git/info/refs?service=git-upload-pack")
check(st == 401, f"gitea: anonymous clone refused ({st})")

# --- Portainer
for _ in range(90):
    try:
        if call("GET", "/api/status")[0] == 200: break
    except Exception: pass
    time.sleep(1)
print("portainer", js(call("GET", "/api/status")[1]).get("Version"))
setup = {"X-Setup-Token": os.environ["SETUP_TOKEN"]} if os.environ.get("SETUP_TOKEN") else {}
st, _ = call("POST", "/api/users/admin/init", {"Username": "admin", "Password": ADMIN_PW}, setup)
check(st == 200, f"admin init ({st})")
jwt = js(call("POST", "/api/auth", {"Username": "admin", "Password": ADMIN_PW})[1])["jwt"]
K = {"X-API-Key": js(call("POST", "/api/users/1/tokens", {"password": ADMIN_PW, "description": "fw-s4-test"}, {"Authorization": "Bearer " + jwt})[1])["rawAPIKey"]}
st, ep = call("POST", "/api/endpoints", headers=K, form={"Name": "fw-s4-local", "EndpointCreationType": "1"})
EID = js(ep)["Id"]
repo_url = GITEA + f"/{GIT_USER}/{REPO}.git"
u = urllib.parse.urlsplit(repo_url)
url_with_creds = urllib.parse.urlunsplit((u.scheme, f"{GIT_USER}:{GIT_PW}@{u.netloc}", u.path, "", ""))
cases = [
    ("fw-s4-k10a", "credentials in RepositoryUsername/RepositoryPassword",
     {"RepositoryURL": repo_url, "RepositoryAuthentication": True, "RepositoryUsername": GIT_USER, "RepositoryPassword": GIT_PW}),
    ("fw-s4-k10b", "credentials embedded in RepositoryURL",
     {"RepositoryURL": url_with_creds, "RepositoryAuthentication": False}),
]
sids = []
for name, label, extra in cases:
    print(f"== git stack {name}: {label}")
    body = {"Name": name, "RepositoryReferenceName": "refs/heads/main", "ComposeFile": "docker-compose.yml", "Env": [], **extra}
    st, cr = call("POST", f"/api/stacks/create/standalone/repository?endpointId={EID}", body, K)
    check(st == 200, f"{name}: created ({st}{'' if st == 200 else ' ' + cr[:200].decode(errors='replace').replace(GIT_PW, '<pw>')})")
    if st != 200: continue
    s = js(cr); sid = s["Id"]; sids.append(sid)
    print(f"  create response: password present={has_pw(cr)}; {describe_git(s)}")
    st, lst = call("GET", "/api/stacks", headers=K)
    item = [x for x in js(lst) if x["Id"] == sid][0]
    print(f"  GET /api/stacks: password present={has_pw(lst)}; {describe_git(item)}")
    if extra.get("RepositoryAuthentication"):
        check(not has_pw(cr) and not has_pw(lst), f"{name}: RepositoryPassword is not returned (Authentication.Password is empty)")
    else:
        print(f"  FINDING: credentials embedded in the URL are returned in GitConfig.URL: {has_pw(lst)}")
    st, one = call("GET", f"/api/stacks/{sid}", headers=K)
    print(f"  GET /api/stacks/{{id}}: password present={has_pw(one)}; {describe_git(js(one))}")
    st, f = call("GET", f"/api/stacks/{sid}/file", headers=K)
    print(f"  GET /api/stacks/{{id}}/file: HTTP {st}, keys={sorted(js(f))}, StackFileContent equals the repo file={js(f).get('StackFileContent') == compose}, password present={has_pw(f)}")
    with open(OUT + "-git-stack-keys.txt", "w") as fh: fh.write("\n".join(sorted(item)) + "\n")
    print(f"  stack fields: Type={item.get('Type')} ProjectPath={item.get('ProjectPath')} EntryPoint={item.get('EntryPoint')}")
    for _ in range(90):
        _, cs = call("GET", f"/api/endpoints/{EID}/docker/containers/json?all=1", headers=K)
        cs = [c for c in js(cs) if c["Labels"].get("com.docker.compose.project") == name]
        if cs and cs[0]["State"] == "running": break
        time.sleep(1)
    lab = cs[0]["Labels"] if cs else {}
    wd = lab.get("com.docker.compose.project.working_dir")
    print(f"  container labels: working_dir={wd} config_files={lab.get('com.docker.compose.project.config_files')}")
    check(bool(cs) and lab.get("com.docker.compose.project") == item["Name"] and wd == item.get("ProjectPath"),
          f"{name}: three-part stack match (EndpointId, Name, working_dir == ProjectPath) holds for a git stack")
    st, ins = call("GET", f"/api/endpoints/{EID}/docker/containers/{cs[0]['Id']}/json", headers=K) if cs else (0, b"")
    print(f"  container inspect: password present={has_pw(ins)}")
for sid in sids:
    for _ in range(60):
        st, _ = call("DELETE", f"/api/stacks/{sid}?endpointId={EID}", headers=K)
        if st != 409: break
        time.sleep(1)
    print(f"  delete stack {sid}: {st}")
sys.exit(FAILED)
