"""Portainer's stack migrate call, and ``associate`` + ``start``, against Ferryway's rules.
Usage: migrate.py <version>. See README.md. PASS/FAIL lines state what the design relies on."""

import sys
import time
import uuid

from lab import APP, Lab, background, check, head, message, overlap, run, say, secret, wait

LOOP = '["sh", "-c", "trap \'exit 0\' TERM; while :; do sleep 0.2; done"]'
COMPOSE = f"""services:
  app:
    image: {APP}
    command: {LOOP}
    restart: always
    environment: {{GREETING: "${{GREETING}}"}}
    volumes: [data:/data, /anon]
volumes:
  data: {{}}
"""
ENV = {"GREETING": "invented-value-one"}
lab = Lab(sys.argv[1])
V245 = lab.version.startswith("2.45")


def restrict(stack):
    """Access for one normal user, so that a kept or lost access rule is visible."""
    rc = stack["ResourceControl"]["Id"]
    lab.must("PUT", f"/api/resource_controls/{rc}", {"AdministratorsOnly": False, "Public": False,
             "Users": [USER], "Teams": []})  # fmt: skip


def mark(node, project):
    """A file in the volume, in the anonymous volume and in the container's own layer."""
    c = f"{project}-app-1"
    for path in ("/data/marker", "/anon/marker", "/root/marker"):
        lab.d(node, "exec", c, "sh", "-c", f"echo {node} > {path}")


def has(node, project, path):
    out = lab.d(node, "exec", f"{project}-app-1", "cat", path, ok=False)
    return out if out in ("a", "b") else "missing"


def precreate(node, project):
    """The arrival volume as Ferryway's pre-copy leaves it."""
    lab.d(node, "volume", "create", "--label", f"com.docker.compose.project={project}",
          "--label", "com.docker.compose.volume=data", "--label",
          "io.ferryway.migration=example", f"{project}_data")  # fmt: skip
    lab.d(node, "run", "--rm", "-v", f"{project}_data:/data", APP, "sh", "-c",
          "echo a > /data/marker")  # fmt: skip


def new(name, compose=COMPOSE, env=ENV):
    s = lab.create(name, compose, env)
    restrict(s)
    say(f"  created: {lab.show(lab.stack(s['Id']))}")
    mark("a", name)
    return s["Id"]


def answer(res):
    status, data, took = res
    say(f"  answer: HTTP {status} after {took:.1f}s {message(data) if status not in (200, 204) else ''}")
    return status


def after(sid, name):
    say(f"  record: {lab.show(lab.stack(sid))}")
    say(f"  {lab.states(name)}")


def s1():
    head("S1 migrate a running stack (what Portainer does by itself)")
    sid = new("s1")
    t = time.time()
    check(answer(lab.migrate(sid, "b")) == 200, "migrate answers 200")
    rows = lab.say_timeline("s1", t)
    o = overlap(rows)
    check(o > 0, f"the stack ran on BOTH nodes for {o:.2f}s (deploy first, remove after)")
    after(sid, "s1")
    s = lab.stack(sid)
    check(s.get("EndpointId") == lab.env["b"] and len(s["Env"]) == 1, "same id, on b, env kept")
    check(len(s["ResourceControl"]["UserAccesses"]) == 1, "access control kept")
    check(lab.call("GET", f"/api/stacks/{sid}/file")[1]["StackFileContent"] == COMPOSE, "file kept")
    check(has("b", "s1", "/data/marker") == "missing", "volume data not moved (new empty volume)")


def s2():
    head("S2 migrate a stack held by Ferryway (stopped, restart 'no'; arrival volume filled)")
    sid = new("s2")
    old = lab.hold("a", "s2")
    precreate("b", "s2")
    t = time.time()
    check(answer(lab.migrate(sid, "b")) == 200, "migrate answers 200")
    rows = lab.say_timeline("s2", t)
    check(not any(e == "a" and a == "start" for _, e, a, _ in rows), "no start on a")
    after(sid, "s2")
    check(has("b", "s2", "/data/marker") == "a", "the filled volume was adopted on b")
    check(has("b", "s2", "/root/marker") == "missing", "container layer not moved")
    left = [r for r in lab.ps("a", "s2") if r["id"] in old]
    check(not left, "the old containers are DELETED on a by the same call")
    check("s2_data" in lab.d("a", "volume", "ls", "-q"), "the named volume stays on a")
    head("S2b migrate back as a rollback")
    lab.hold("b", "s2")
    t = time.time()
    answer(lab.migrate(sid, "a"))
    lab.say_timeline("s2", t)
    after(sid, "s2")
    check(has("a", "s2", "/data/marker") == "a", "old named volume used again")
    check(has("a", "s2", "/root/marker") == "missing", "old container layer LOST")
    check(has("a", "s2", "/anon/marker") == "missing", "old anonymous volume no longer attached")


def s3():
    head("S3 stop in Portainer, then migrate")
    sid = new("s3")
    st = lab.call("POST", f"/api/stacks/{sid}/stop?endpointId={lab.env['a']}")
    answer(st)
    check(not lab.ps("a", "s3"), "Portainer's stop REMOVES the containers (compose down)")
    t = time.time()
    answer(lab.migrate(sid, "b"))
    lab.say_timeline("s3", t)
    after(sid, "s3")
    check(lab.running("b", "s3") == 1, "a stopped stack is STARTED on b")
    check(lab.stack(sid)["Status"] == 2, "its record still says 2 (inactive) while it runs")


def s4():
    head("S4 the deploy on the target fails (port taken on b)")
    lab.d("b", "run", "-d", "--name", "holder", "-p", "8088:80", "alpine:3.22", "sleep", "9999")
    c = COMPOSE.replace("    restart: always", '    restart: always\n    ports: ["8088:80"]')
    sid = new("s4", c)
    old = lab.hold("a", "s4")
    t = time.time()
    check(answer(lab.migrate(sid, "b")) == 500, "migrate answers 500")
    lab.say_timeline("s4", t)
    after(sid, "s4")
    check(lab.stack(sid)["EndpointId"] == lab.env["a"], "the record stays on a")
    check([r["id"] for r in lab.ps("a", "s4")] == old, "the old containers are untouched")
    check(bool(lab.ps("b", "s4")), "Portainer leaves the half-made stack on b")
    lab.d("b", "rm", "-f", "holder")
    check(answer(lab.migrate(sid, "b")) == 409, "a retry is refused while those are there")


def s5():
    head("S5 the source agent does not answer (source stack running)")
    sid = new("s5")
    lab.d("a", "stop", "pagent")
    t = time.time()
    check(answer(lab.migrate(sid, "b")) == 500, "migrate answers 500")
    lab.say_timeline("s5", t)
    lab.d("a", "start", "pagent")
    time.sleep(3)
    after(sid, "s5")
    both = lab.running("a", "s5"), lab.running("b", "s5")
    check(both == (1, 1), f"the stack RUNS ON BOTH nodes, with no end: a={both[0]} b={both[1]}")
    check(lab.stack(sid)["EndpointId"] == lab.env["a"], "the record still points to a")
    check(answer(lab.migrate(sid, "b")) == 409, "a retry is refused")


def s6():
    head("S6 how long the call takes; an answer lost by the client")
    slow = f"""services:
  first:
    image: {APP}
    command: {LOOP}
    healthcheck: {{test: ["CMD-SHELL", "test -e /tmp/ok || (sleep 12; touch /tmp/ok)"], interval: 1s, timeout: 30s}}
  app:
    image: {APP}
    command: {LOOP}
    depends_on: {{first: {{condition: service_healthy}}}}
"""
    t = time.time()
    s = lab.must(
        "POST", f"/api/stacks/create/standalone/string?endpointId={lab.env['a']}",
        {"name": "s6", "stackFileContent": slow, "env": []},
    )  # fmt: skip
    say(f"  create answered after {time.time() - t:.1f}s, status {s['Status']}")
    lab.settled(s["Id"])
    say(f"  settled after {time.time() - t:.1f}s")
    lab.hold("a", "s6")
    t = time.time()
    th, box = background(lambda: lab.migrate(s["Id"], "b", timeout=5))
    time.sleep(3)
    say(f"  during the call: {lab.show(lab.stack(s['Id']))}")
    th.join()
    check(box[0][0] == 0, "the client gave up after 5s")
    wait(lambda: lab.stack(s["Id"])["EndpointId"] == lab.env["b"], 60, "the move to finish")
    say(f"  Portainer went on by itself and finished after {time.time() - t:.1f}s")
    check(time.time() - t > 8, "the call is synchronous and survives a lost client")


def git_compose(text):
    """Portainer's Git redeploy always pulls: this one image must exist in a registry. The
    label makes every commit a visible change (Compose recreates the container)."""
    return COMPOSE.replace(APP, "alpine:3.22").replace(
        "    restart: always", f"    restart: always\n    labels: {{rev: {text}}}"
    )


def git_push(text):
    script = (
        f"cd /srv/work && cat > docker-compose.yml && echo {text} > note && "
        "git add -A && git commit -qm lab && git push -q origin HEAD:main"
    )
    run("docker", "exec", "-i", f"{lab.p}-git", "sh", "-c", script, stdin=git_compose(text).encode())


def git_stack(name, auto):
    body = {
        "Name": name, "RepositoryURL": f"http://{lab.p}-git/cgi-bin/git/app.git",
        "RepositoryReferenceName": "refs/heads/main", "ComposeFile": "docker-compose.yml",
        "Env": [{"name": "GREETING", "value": "invented-value-one"}], "AutoUpdate": auto,
    }  # fmt: skip
    s = lab.must(
        "POST", f"/api/stacks/create/standalone/repository?endpointId={lab.env['a']}", body
    )
    s = lab.settled(s["Id"])
    restrict(s)
    mark("a", name)
    say(f"  created: {lab.show(lab.stack(s['Id']))}")
    return s["Id"]


def s7():
    head("S7 git and uploaded-file stacks through migrate")
    hook = secret(str(uuid.uuid4()))
    sid = git_stack("s7", {"Webhook": hook})
    lab.hold("a", "s7")
    check(answer(lab.migrate(sid, "b")) == 200, "git stack: migrate answers 200")
    after(sid, "s7")
    s = lab.stack(sid)
    check(bool(s.get("GitConfig")), "git link kept")
    check((s.get("AutoUpdate") or {}).get("Webhook") == hook, "webhook kept")
    git_push("two")
    t = time.time()
    answer(lab.call("POST", f"/api/stacks/webhooks/{hook}", auth={}))
    webhook_on_b("s7", t)
    q = f"?endpointId={lab.env['a']}"
    up = lab.must("POST", f"/api/stacks/create/standalone/file{q}",
                  form={"Name": "s7up", "file": COMPOSE.encode(),
                        "Env": '[{"name":"GREETING","value":"invented-value-one"}]'})  # fmt: skip
    lab.settled(up["Id"])
    lab.hold("a", "s7up")
    check(answer(lab.migrate(up["Id"], "b")) == 200, "uploaded-file stack: migrate answers 200")
    after(up["Id"], "s7up")


def webhook_on_b(project, since):
    """The redeploy after a commit: seen on b, nothing on a."""
    wait(lambda: any(a == "start" for *_, a, _ in lab.timeline(project, since)), 60, "the redeploy")
    rows = lab.say_timeline(project, since)
    check({e for _, e, *_ in rows} == {"b"}, "after a commit the webhook redeploys on b, nothing on a")


def s8():
    head("S8 a held stack whose Portainer record stays on the old node: Git updates")
    hook = secret(str(uuid.uuid4()))
    sid = git_stack("s8", {"Webhook": hook})
    lab.hold("a", "s8")
    git_push("three")
    t = time.time()
    answer(lab.call("POST", f"/api/stacks/webhooks/{hook}", auth={}))
    try:
        wait(lambda: lab.running("a", "s8") == 1, 60, "the redeploy")
    except RuntimeError:
        say("  no start within 60s")
    lab.say_timeline("s8", t)
    after(sid, "s8")
    check(lab.running("a", "s8") == 1, "HAZARD: the webhook STARTS the held stack on a again")
    sid = git_stack("s8p", {"Interval": "1m"})
    lab.hold("a", "s8p")
    git_push("four")
    t = time.time()
    try:
        wait(lambda: lab.running("a", "s8p") == 1, 100, "the poll")
    except RuntimeError:
        say("  no start within 100s")
    lab.say_timeline("s8p", t)
    check(lab.running("a", "s8p") == 1, "HAZARD: the 1m Git poll STARTS the held stack on a again")


def s9():
    head("S9 migrate while a stopped container of that project is on the target")
    sid = new("s9")
    lab.hold("a", "s9")
    lab.d("b", "create", "--label", "com.docker.compose.project=s9", "--name", "s9x", APP)
    check(answer(lab.migrate(sid, "b")) == 409, "refused: any container, even stopped, counts")
    say("  so the call cannot adopt a stack that already runs on b")


def associate(sid, to, running=False):
    q = f"?endpointId={lab.env[to]}&orphanedRunning={'true' if running else 'false'}"
    return lab.call("PUT", f"/api/stacks/{sid}/associate{q}")


def start(sid, node, timeout=300):
    return lab.call("POST", f"/api/stacks/{sid}/start?endpointId={lab.env[node]}", timeout=timeout)


def a1():
    head("A1 associate + start instead of migrate (held stack, git with webhook)")
    hook = secret(str(uuid.uuid4()))
    sid = git_stack("a1", {"Webhook": hook})
    old = lab.hold("a", "a1")
    precreate("b", "a1")
    t = time.time()
    check(answer(associate(sid, "b")) == 200, "associate answers 200 on a live, known environment")
    check(not lab.timeline("a1", t), "associate touched no container on either node")
    say(f"  record: {lab.show(lab.stack(sid))}")
    check(answer(start(sid, "b")) == 200, "start answers 200")
    lab.say_timeline("a1", t)
    after(sid, "a1")
    check([r["id"] for r in lab.ps("a", "a1")] == old, "the old containers are INTACT on a")
    check(lab.running("a", "a1") == 0 and lab.running("b", "a1") == 1, "runs on b only")
    check(has("b", "a1", "/data/marker") == "a", "the filled volume was adopted on b")
    s = lab.stack(sid)
    check(len(s["ResourceControl"]["UserAccesses"]) == 1, "access control kept")
    check((s.get("AutoUpdate") or {}).get("Webhook") == hook and bool(s["GitConfig"]), "git, webhook kept")
    git_push("five")
    t = time.time()
    lab.call("POST", f"/api/stacks/webhooks/{hook}", auth={})
    webhook_on_b("a1", t)
    mark("b", "a1")
    head("A2 rollback of A1")
    lab.hold("b", "a1")
    t = time.time()
    check(answer(associate(sid, "a", running=True)) == 200, "associate back answers 200")
    ids = [r["id"] for r in lab.ps("b", "a1")]
    lab.d("b", "rm", *ids)  # Ferryway: stack.remove with the arrival hold
    lab.d("a", "update", "--restart=always", *old)
    lab.d("a", "start", *old)  # Ferryway: stack.start HELD
    after(sid, "a1")
    check([r["id"] for r in lab.ps("a", "a1")] == old, "the SAME old containers run again")
    check(has("a", "a1", "/root/marker") == "a", "container layer kept")
    check(has("a", "a1", "/anon/marker") == "a", "anonymous volume kept")
    check(lab.stack(sid)["Status"] == 1, "the record says active on a")
    q = f"?endpointId={lab.env['a']}"
    check(answer(lab.call("POST", f"/api/stacks/{sid}/stop{q}")) == 200, "Portainer manages it")


def a3():
    head("A3 associate + start when the deploy fails, then again")
    lab.d("b", "run", "-d", "--name", "holder2", "-p", "8089:80", "alpine:3.22", "sleep", "9999")
    c = COMPOSE.replace("    restart: always", '    restart: always\n    ports: ["8089:80"]')
    sid = new("a3", c)
    old = lab.hold("a", "a3")
    associate(sid, "b")
    check(answer(start(sid, "b")) == 500, "start answers 500")
    after(sid, "a3")
    check([r["id"] for r in lab.ps("a", "a3")] == old, "the old containers are intact")
    lab.d("b", "rm", "-f", "holder2")
    say("  start again without cleaning up:")
    answer(start(sid, "b"))
    lab.d("b", "rm", "-f", *[r["id"] for r in lab.ps("b", "a3")])
    say("  start again after removing the leftovers:")
    answer(start(sid, "b"))
    associate(sid, "b")
    say("  associate again, then start:")
    check(answer(start(sid, "b")) == 200, "associate resets the error state; start works")
    after(sid, "a3")


def a4():
    head("A4 a lost start answer; associate back while the start still runs")
    slow = f"""services:
  first:
    image: {APP}
    command: {LOOP}
    healthcheck: {{test: ["CMD-SHELL", "test -e /tmp/ok || (sleep 12; touch /tmp/ok)"], interval: 1s, timeout: 30s}}
  app:
    image: {APP}
    command: {LOOP}
    depends_on: {{first: {{condition: service_healthy}}}}
"""
    s = lab.create("a4", slow)
    sid = s["Id"]
    lab.hold("a", "a4")
    associate(sid, "b")
    t = time.time()
    check(answer(start(sid, "b", timeout=4))== 0, "the client gave up after 4s")
    say(f"  during the start: {lab.show(lab.stack(sid))}")
    associate(sid, "a")
    say(f"  associated back at once: {lab.show(lab.stack(sid))}")
    wait(lambda: lab.running("b", "a4") == 2, 60, "the start to finish on b")
    time.sleep(2)
    say(f"  the start finished after {time.time() - t:.1f}s: {lab.show(lab.stack(sid))}")
    check(lab.stack(sid)["EndpointId"] == lab.env["b"],
          "HAZARD: a running start overwrites the record: settle it before associating back")  # fmt: skip


def m1():
    head("M1 migrate only at the final confirmation (temporary stack on b until then)")
    sid = new("m1")
    old = lab.hold("a", "m1")
    precreate("b", "m1")
    tmp = lab.create("m1", COMPOSE, ENV, node="b")["Id"]
    lab.d("b", "exec", "m1-app-1", "sh", "-c", "echo b > /root/marker; echo b > /anon/marker")
    check([r["id"] for r in lab.ps("a", "m1")] == old, "before the confirmation a is intact")
    t = time.time()
    lab.must("DELETE", f"/api/stacks/{tmp}?endpointId={lab.env['b']}")
    check(answer(lab.migrate(sid, "b")) == 200, "migrate answers 200")
    rows = lab.say_timeline("m1", t)
    down = [x for x, e, a, _ in rows if e == "b" and a == "die"]
    up = [x for x, e, a, _ in rows if e == "b" and a == "start"]
    say(f"  second stop at the confirmation: {max(up) - min(down):.1f}s (one small container)")
    after(sid, "m1")
    check(has("b", "m1", "/data/marker") == "a", "named volume kept")
    check(has("b", "m1", "/root/marker") == "missing", "the new node's container layer is LOST")
    check(has("b", "m1", "/anon/marker") == "missing", "its anonymous volume is detached")


if __name__ == "__main__":
    say(f"Portainer CE {lab.version}, agents {lab.version}, node a Engine 28.0.4, node b 29.10.0")
    failed = []
    try:
        lab.up()
        user = {"username": "user-example", "password": secret("lab-user-" + uuid.uuid4().hex), "role": 2}
        USER = lab.must("POST", "/api/users", user)["Id"]
        from lab import HERE
        run("docker", "run", "-d", "--name", f"{lab.p}-git", "--network", lab.net, "-v",
            f"{HERE}/gitserver.sh:/gitserver.sh:ro", "python:3.13-alpine", "sh", "/gitserver.sh")  # fmt: skip
        wait(lambda: run("docker", "exec", f"{lab.p}-git", "ls", "/srv/ready"), 90, "git server")
        git_push("one")
        only = sys.argv[2:]
        for fn in (s1, s2, s3, s4, s5, s6, s7, s8, s9, a1, a3, a4, m1):
            if only and fn.__name__ not in only:
                continue
            try:
                fn()
            except Exception as err:  # noqa: BLE001 - a broken check is reported, the rest runs
                failed.append(fn.__name__)
                say(f"  SCRIPT ERROR in {fn.__name__}: {type(err).__name__} {err}")
    finally:
        lab.down()
    from lab import RESULTS
    say(f"\n{RESULTS['PASS']} PASS, {RESULTS['FAIL']} FAIL, script errors: {failed or 'none'}")
