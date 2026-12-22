"""Portainer's own configuration backup and restore, on real instances.
Usage: backup.py <version> <other version>. Prints file names, sizes and yes/no only: the
archive holds the database, keys and environment values. See README.md."""

import hashlib
import io
import re
import sys
import tarfile
import threading
import time
import uuid

import migrate as m
from lab import RESULTS, background, check, head, run, say, secret, wait

lab = m.lab
OTHER = sys.argv[2]
PASSWORD = secret("lab-archive-" + uuid.uuid4().hex)
SLOW = m.COMPOSE.replace("volumes: [data:/data, /anon]", "volumes: [data:/data]").replace(
    "services:\n",
    f"""services:
  first:
    image: {m.APP}
    command: {m.LOOP}
    healthcheck: {{test: ["CMD-SHELL", "test -e /tmp/ok || (sleep 12; touch /tmp/ok)"], interval: 1s, timeout: 30s}}
""",
).replace("    restart: always", "    restart: always\n    depends_on: {first: {condition: service_healthy}}")


def backup(password="", **kw):
    time.sleep(1.2)  # never two in one second: see rapid.py
    return lab.call("POST", "/api/backup", {"password": password}, raw=True, **kw)


def members(archive):
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        return {i.name.lstrip("./"): (tar.extractfile(i).read() if i.isfile() else None) for i in tar}


def shape(name):
    name = re.sub(r"export-\d+", "export-<time>", name)
    return re.sub(r"^\d{4}-\d\d-\d\d_[\d-]+/", "", name)


def digest(files, name):
    data = next((v for k, v in files.items() if shape(k) == name), None)
    return hashlib.sha256(data).hexdigest() if data else None


def state(name):
    return run("docker", "inspect", "-f", "{{.State.Status}} exit={{.State.ExitCode}}", f"{lab.p}-{name}")


def restore(archive, password="", token=""):
    form = {"file": archive, "password": password}
    st, data, took = lab.call("POST", "/api/restore", form=form,
                              auth={"X-Setup-Token": token} if token else {})  # fmt: skip
    text = f"{data.get('message')} / {str(data.get('details'))[:200]}" if isinstance(data, dict) else ""
    say(f"  restore: HTTP {st} after {took:.2f}s {text}")
    return st


def restored(name, version):
    """The restored instance, without touching its container: does it answer as the old one?"""
    c = f"{lab.p}-{name}"
    t = time.time()
    try:
        wait(lambda: lab.call("GET", "/api/endpoints")[0] == 200, 40, "the old API key")
        say(f"  it answers to the old API key {time.time() - t:.1f}s after the restore, by itself; "
            f"container: {state(name)}, restarts {run('docker', 'inspect', '-f', '{{.RestartCount}}', c)}")  # fmt: skip
    except RuntimeError:
        say(f"  it does not come up: {state(name)}")
        for line in run("docker", "logs", "--tail", "3", c, ok=False).splitlines():
            say("    log: " + re.sub(r"\x1b\[[0-9;]*m", "", line)[:260])
        return False
    status, envs, _ = lab.call("GET", "/api/endpoints")
    say(f"  version {lab.call('GET', '/api/status', auth={})[1].get('Version')}; the old API key answers {status}")
    if status != 200:
        return False
    stacks = lab.must("GET", "/api/stacks")
    say(f"  environments={sorted(e['Name'] for e in envs)} stacks={sorted(s['Name'] for s in stacks)}")
    info = [lab.call("GET", f"/api/endpoints/{i}/docker/info")[0] for i in lab.env.values()]
    say(f"  Docker of the environments through the restored instance: {info}")
    values = [p["value"] for s in stacks if s["Name"] == "k1" for p in s["Env"]]
    check(values == [m.ENV["GREETING"]], "the stack's environment value is back")
    return True


def k1():
    head("K1 what the archive holds, size and time")
    for i in (1, 2, 3):
        lab.create(f"k{i}", m.COMPOSE, m.ENV)
    st, plain, took = backup()
    say(f"  no password: HTTP {st}, {len(plain)} bytes, {took:.2f}s, gzip={plain[:2] == bytes([31, 139])}")
    files = members(plain)
    say(f"  members: {sorted({shape(n) for n in files if n})}")
    everything = b"".join(v for v in files.values() if v)
    check(m.ENV["GREETING"].encode() in everything, "stack environment values are inside, in clear")
    st, enc, took = backup(PASSWORD)
    say(f"  with a password: HTTP {st}, {len(enc)} bytes, {took:.2f}s, header={enc[:10]!r}")
    check(enc[:2] != bytes([31, 139]) and m.ENV["GREETING"].encode() not in enc, "encrypted as a whole")
    check(enc != backup(PASSWORD)[1], "two encrypted archives of the same state differ")
    left = run("docker", "run", "--rm", "-v", f"{lab.p}-portainer-data:/d", "alpine:3.22",
               "find", "/d/backup", "-type", "f")  # fmt: skip
    say(f"  files under /data/backup afterwards: {left.split()}")
    check(not left, "no archive is left on Portainer's volume (an empty folder may stay)")
    return enc


def k2():
    head("K2 who may call it")
    say(f"  no login: {lab.call('POST', '/api/backup', {}, auth={})[0]}")
    pw = secret("lab-user-" + uuid.uuid4().hex)
    lab.must("POST", "/api/users", {"username": "user-example", "password": pw, "role": 2})
    key = lab.api_key("user-example", pw)
    st = lab.call("POST", "/api/backup", {}, auth={"X-API-Key": key}, raw=True)[0]
    check(st in (401, 403), f"a normal user's API key is refused ({st})")
    say(f"  administrator's API key, no body: {lab.call('POST', '/api/backup', raw=True)[0]}")
    check(backup()[0] == 200, "administrator's API key: 200")


def k3():
    head("K3 effect on a running Portainer")
    before = [r["id"] for r in lab.ps("a", "k1")]
    stop, reads, writes = threading.Event(), [], []

    def poll(method, path, box):
        n = 0
        while not stop.is_set():
            n += 1
            body = {"name": f"t-{method}-{n}-{uuid.uuid4().hex[:6]}"} if method == "POST" else None
            st, _, took = lab.call(method, path, body)
            box.append((st, took))

    ts = [threading.Thread(target=poll, args=a) for a in
          (("GET", "/api/stacks", reads), ("POST", "/api/tags", writes))]  # fmt: skip
    [t.start() for t in ts]
    took = [backup(PASSWORD)[2] for _ in range(10)]
    stop.set()
    [t.join() for t in ts]
    say(f"  10 backups, 1.2s apart: longest {max(took):.2f}s")
    for name, box in (("reads", reads), ("writes", writes)):
        say(f"  {len(box)} {name} meanwhile: statuses {sorted({s for s, _ in box})}, longest {max(t for _, t in box):.2f}s")
    if m.V245:
        check(all(s == 200 for s, _ in reads + writes), "nothing refused")
    else:
        say("  2.39 closes its database for the copy: a few reads may get 401 (reads.py)")
    check([r["id"] for r in lab.ps("a", "k1")] == before, "no container touched")
    head("K4 a backup while a deployment call runs (12s health check)")
    s = lab.create("k4", SLOW, m.ENV)
    lab.must("POST", f"/api/stacks/{s['Id']}/stop?endpointId={lab.env['a']}")
    t = time.time()
    th, _ = background(lambda: m.start(s["Id"], "a"))
    time.sleep(1)
    bt, box = background(lambda: lab.call("POST", "/api/backup", {"password": PASSWORD}, raw=True))
    time.sleep(1)
    st, _, w = lab.call("POST", "/api/tags", {"name": "t-wait"})
    say(f"  a small write sent after the backup call: {st} after {w:.1f}s")
    bt.join()
    th.join()
    say(f"  the backup answered {box[0][0]} after {box[0][2]:.1f}s; the start took {time.time() - t:.1f}s")
    check(box[0][2] > 5, "the backup waits for the running write call to end")


def k5(archive):
    head("K5 restore")
    say("  into the running, initialised instance, without and with its first setup token:")
    first = restore(archive, PASSWORD)
    second = restore(archive, PASSWORD, lab.token("portainer"))
    check(first in (400, 403) and second == 400, f"refused ({first}, {second})")
    run("docker", "stop", f"{lab.p}-portainer")
    say("  the old instance is off; a new one, empty:")
    token = lab.portainer("fresh")
    say(f"  setup token printed in its log: {bool(token)}")
    check(restore(archive, PASSWORD) == 403, "without the setup token: 403")
    check(restore(archive, "wrong", token) == 500, "wrong password: 500")
    check(restore(archive, PASSWORD, token) == 200, "right password and token: 200")
    check(restored("fresh", lab.version), "the restored instance answers to the old API key")
    first, second = members(ORIGINAL), members(backup()[1])
    for f in ("portainer.key", "certs/cert.pem", "certs/key.pem"):
        a, b = digest(first, f), digest(second, f)
        say(f"  {f}: {'not in the archive' if a is None else 'same as before' if a == b else 'DIFFERENT'}")
    run("docker", "stop", f"{lab.p}-fresh")


def k6(archive):
    head(f"K6 the {lab.version} archive into {OTHER}")
    token = lab.portainer("cross", OTHER)
    restore(archive, PASSWORD, token)
    say(f"  usable: {restored('cross', OTHER)}")


if __name__ == "__main__":
    say(f"Portainer CE {lab.version} (other: {OTHER})")
    failed, enc, ORIGINAL = [], b"", b""
    try:
        lab.up()
        for fn in (k1, k2, k3, k5, k6):
            try:
                if fn is k1:
                    enc = fn()
                elif fn in (k5, k6):
                    if fn is k5:
                        ORIGINAL = backup()[1]
                    fn(enc)
                else:
                    fn()
            except Exception as err:  # noqa: BLE001 - a broken check is reported, the rest runs
                failed.append(fn.__name__)
                say(f"  SCRIPT ERROR in {fn.__name__}: {type(err).__name__} {err}")
    finally:
        lab.down()
    say(f"\n{RESULTS['PASS']} PASS, {RESULTS['FAIL']} FAIL, script errors: {failed or 'none'}")
