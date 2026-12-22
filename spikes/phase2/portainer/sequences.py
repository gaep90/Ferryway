"""The candidate sequences in detail: associate + start with a string stack, automatic Git
updates suspended and put back, multi-file Git stacks, failures of "migrate at the confirmation".
Usage: sequences.py <version>. See README.md."""

import sys
import time
import uuid

import migrate as m
from lab import APP, HERE, RESULTS, check, head, run, say, secret, wait

lab = m.lab
USERPASS = secret("lab-git-" + uuid.uuid4().hex)


def push(files, text, work="work"):
    """Commit ``files`` ({path: content}) and a changed note."""
    for path, content in {**files, "note": text}.items():
        run("docker", "exec", "-i", f"{lab.p}-git", "sh", "-c",
            f"mkdir -p /srv/{work}/$(dirname {path}) && cat > /srv/{work}/{path}",
            stdin=content.encode())  # fmt: skip
    run("docker", "exec", f"{lab.p}-git", "sh", "-c",
        f"cd /srv/{work} && git add -A && git commit -qm lab && git push -q origin HEAD:main")  # fmt: skip


def git(name, auto, locked=False, repo="app", **extra):
    body = {
        "Name": name, "RepositoryURL": f"http://{lab.p}-git{':81' if locked else ''}/cgi-bin/git/{repo}.git",
        "RepositoryReferenceName": "refs/heads/main", "ComposeFile": "docker-compose.yml",
        "Env": [{"name": "GREETING", "value": "invented-value-one"}], "AutoUpdate": auto, **extra,
    }  # fmt: skip
    if locked:
        body |= {"RepositoryAuthentication": True, "RepositoryUsername": "lab",
                 "RepositoryPassword": USERPASS}  # fmt: skip
    s = lab.must(
        "POST", f"/api/stacks/create/standalone/repository?endpointId={lab.env['a']}", body
    )
    s = lab.settled(s["Id"])
    say(f"  created: {lab.show(lab.stack(s['Id']))}")
    return s["Id"]


def webhook(hook):
    status = lab.call("POST", f"/api/stacks/webhooks/{hook}", auth={})[0]
    say(f"  webhook answers {status}")
    return status


def set_auto(sid, auto):
    """``POST /stacks/{id}/git`` with everything as read, only AutoUpdate changed. 2.45: the
    Git source is named by id, its login is not touched. 2.39: the saved password is not
    readable, it is sent empty and Portainer keeps the one it has."""
    s = lab.stack(sid)
    g = s["GitConfig"]
    login = g.get("Authentication") or {}
    body = {
        "AutoUpdate": auto, "Env": s["Env"], "RepositoryReferenceName": g["ReferenceName"],
        "TLSSkipVerify": g.get("TLSSkipVerify", False),
        "RepositoryAuthentication": bool(login), "RepositoryUsername": login.get("Username", ""),
        "RepositoryPassword": "",
    }  # fmt: skip
    if s.get("GitSourceId"):
        body |= {"SourceID": s["GitSourceId"]}
    say(f"  named by source id: {bool(s.get('GitSourceId'))}")
    return m.answer(lab.call("POST", f"/api/stacks/{sid}/git?endpointId={s['EndpointId']}", body))


def b1():
    head("B1 associate + start with a string stack, and its rollback")
    sid = m.new("b1")
    old = lab.hold("a", "b1")
    m.precreate("b", "b1")
    lab.d("a", "stop", "pagent")
    say("  the old node's Portainer agent is off from here to the start")
    t = time.time()
    check(m.answer(m.associate(sid, "b")) == 200, "associate answers 200")
    check(m.answer(m.start(sid, "b")) == 200, "start answers 200 (only the new node is called)")
    lab.d("a", "start", "pagent")
    lab.say_timeline("b1", t)
    m.after(sid, "b1")
    check([r["id"] for r in lab.ps("a", "b1")] == old, "the old containers are INTACT on a")
    check((lab.running("a", "b1"), lab.running("b", "b1")) == (0, 1), "runs on b only")
    check(m.has("b", "b1", "/data/marker") == "a", "the filled volume was adopted on b")
    check(lab.call("GET", f"/api/stacks/{sid}/file")[1]["StackFileContent"] == m.COMPOSE, "file kept")
    check(len(lab.stack(sid)["ResourceControl"]["UserAccesses"]) == 1, "access control kept")
    say("  rollback:")
    ids = lab.hold("b", "b1")
    check(m.answer(m.associate(sid, "a", running=True)) == 200, "associate back answers 200")
    lab.d("b", "rm", *ids)
    lab.d("a", "update", "--restart=always", *old)
    lab.d("a", "start", *old)
    m.after(sid, "b1")
    check([r["id"] for r in lab.ps("a", "b1")] == old, "the SAME old containers run again")
    check(m.has("a", "b1", "/root/marker") == "a", "container layer kept")
    check(m.has("a", "b1", "/anon/marker") == "a", "anonymous volume kept")


def b2():
    head("B2 automatic Git updates suspended before the stop, put back after (login kept)")
    hook = secret(str(uuid.uuid4()))
    push({"docker-compose.yml": m.git_compose("b2-one")}, "b2-one")
    sid = git("b2", {"Webhook": hook}, locked=True)
    check(set_auto(sid, None) == 200, "suspend answers 200")
    say(f"  record: {lab.show(lab.stack(sid))}")
    old = lab.hold("a", "b2")
    push({"docker-compose.yml": m.git_compose("b2-two")}, "b2-two")
    t = time.time()
    check(webhook(hook) == 404, "the webhook is unknown while suspended")
    time.sleep(8)
    check(not lab.timeline("b2", t), "nothing starts on either node")
    m.associate(sid, "b")
    check(m.answer(m.start(sid, "b")) == 200, "start on b answers 200")
    check(set_auto(sid, {"Webhook": hook}) == 200, "the same webhook is accepted again")
    s = lab.stack(sid)
    check((s.get("AutoUpdate") or {}).get("Webhook") == hook, "same webhook id")
    check(len(s["Env"]) == 1, "env kept")
    before = [r["id"] for r in lab.ps("b", "b2")]
    push({"docker-compose.yml": m.git_compose("b2-three")}, "b2-three")
    t = time.time()
    check(webhook(hook) == 204, "the webhook answers 204")
    wait(lambda: [r["id"] for r in lab.ps("b", "b2")] != before, 40, "the redeploy on b")
    say("  the redeploy pulled from the repository that asks for the login: password kept")
    check(not any(e == "a" for _, e, *_ in lab.timeline("b2", t)), "nothing on a")
    check([r["id"] for r in lab.ps("a", "b2")] == old, "old containers intact")


def b3():
    head("B3 the 1m Git poll (own repository), with a control for each step")
    run("docker", "exec", f"{lab.p}-git", "sh", "-c",
        "cd /srv && git init -q --bare git/poll.git && git clone -q git/poll.git workpoll 2>/dev/null")  # fmt: skip

    def commit(text):
        push({"docker-compose.yml": m.git_compose(text)}, text, work="workpoll")
        return time.time()

    def started(node, since, seconds=130):
        end = time.time() + seconds
        while time.time() < end:
            if any(e == node and a == "start" for _, e, a, _ in lab.timeline("b3", since)):
                return True
            time.sleep(2)
        return False

    commit("b3-one")
    sid = git("b3", {"Interval": "1m"}, repo="poll")
    src = lab.stack(sid).get("GitSourceId")
    if src:
        check(not started("a", commit("b3-zero")),
              "2.45: an interval sent with the stack starts no poll (the source has none)")  # fmt: skip
        lab.must("PUT", f"/api/gitops/sources/{src}", {"interval": "1m"})
        say("  interval set on the Git source")
    check(started("a", commit("b3-two")), "control: the poll redeploys a running stack after a commit")
    lab.hold("a", "b3")
    check(started("a", commit("b3-three")), "HAZARD: the poll STARTS a held stack on the old node")
    lab.hold("a", "b3")
    set_auto(sid, None)
    if src:
        check(started("a", commit("b3-four")),
              "2.45: AutoUpdate null alone does NOT stop the poll (it belongs to the source)")  # fmt: skip
        lab.hold("a", "b3")
    old = [r["id"] for r in lab.ps("a", "b3")]
    check(m.answer(m.associate(sid, "a")) == 200, "associate to its OWN environment, not running: 200")
    say(f"  record: {lab.show(lab.stack(sid))}")
    check([r["id"] for r in lab.ps("a", "b3")] == old, "that call touched no container")
    t = commit("b3-five")
    check(not started("a", t) and not started("b", t, 1), "AutoUpdate null + inactive record: no start in 130s")


def b4():
    head("B4 Git stack of two Compose files with an env_file from the repository")
    base = f"services:\n  app:\n    image: {APP}\n    command: {m.LOOP}\n    env_file: [app.env]\n"
    more = f"services:\n  extra:\n    image: {APP}\n    command: {m.LOOP}\n"
    push({"multi/base.yml": base, "multi/more.yml": more, "multi/app.env": "FROM_FILE=yes\n"}, "b4")
    sid = git("b4", None, ComposeFile="multi/base.yml", AdditionalFiles=["multi/more.yml"])
    lab.hold("a", "b4")
    m.associate(sid, "b")
    check(m.answer(m.start(sid, "b")) == 200, "start on b answers 200")
    m.after(sid, "b4")
    check(lab.running("b", "b4") == 2, "both files' services run on b")
    out = lab.d("b", "exec", "b4-app-1", "printenv", "FROM_FILE", ok=False)
    check(out == "yes", "the env_file was read")


def b5():
    head("B5 after a move: DELETE of the stack with the OLD node's environment id")
    sid = m.new("b5")
    old = lab.hold("a", "b5")
    m.associate(sid, "b")
    check(m.answer(m.start(sid, "b")) == 200, "start on b answers 200")
    m.answer(lab.call("DELETE", f"/api/stacks/{sid}?endpointId={lab.env['a']}"))
    say(f"  record: {lab.stack(sid)}" if "gone" in lab.stack(sid) else f"  record: {lab.show(lab.stack(sid))}")
    say(f"  {lab.states('b5')}")
    check("gone" in lab.stack(sid), "HAZARD: the live stack's record is deleted")
    check(lab.running("b", "b5") == 1, "its containers still run on b, now unknown to Portainer")
    check(not [r for r in lab.ps("a", "b5") if r["id"] in old], "the old containers are deleted on a")


def way_back(name, compose):
    """After a failed migrate at the confirmation: leftovers off b, the text stack again."""
    left = [r["id"] for r in lab.ps("b", name)]
    if left:
        lab.d("b", "rm", "-f", *left)
    for s in lab.must("GET", "/api/stacks"):
        if s["Name"] == name and s["EndpointId"] == lab.env["b"]:
            lab.call("DELETE", f"/api/stacks/{s['Id']}?endpointId={lab.env['b']}")
    try:
        lab.create(name, compose, m.ENV, node="b")
    except RuntimeError as err:
        say(f"    {str(err)[:150]}")
    return lab.running("b", name) == 1


def m2():
    head("M2 migrate at the confirmation, the deploy fails (port taken meanwhile)")
    c = m.COMPOSE.replace("    restart: always", '    restart: always\n    ports: ["8090:80"]')
    sid = m.new("m2", c)
    old = lab.hold("a", "m2")
    m.precreate("b", "m2")
    tmp = lab.create("m2", c, m.ENV, node="b")["Id"]
    lab.must("DELETE", f"/api/stacks/{tmp}?endpointId={lab.env['b']}")
    lab.d("b", "run", "-d", "--name", "holder3", "-p", "8090:80", "alpine:3.22", "sleep", "9999")
    check(m.answer(lab.migrate(sid, "b")) == 500, "migrate answers 500")
    m.after(sid, "m2")
    check((lab.running("a", "m2"), lab.running("b", "m2")) == (0, 0),
          "the confirmed stack is DOWN on both nodes")  # fmt: skip
    check([r["id"] for r in lab.ps("a", "m2")] == old, "the old containers are still there")
    say("  way back: the temporary text stack again, cause still there, then gone")
    for cause in ("still there", "gone"):
        if cause == "gone":
            lab.d("b", "rm", "-f", "holder3")
        ok = way_back("m2", c)
        check(ok == (cause == "gone"), f"cause {cause}: the stack is {'UP' if ok else 'still down'} on b")
    check(m.has("b", "m2", "/data/marker") == "a", "with its named volume")
    check(lab.running("a", "m2") == 0, "nothing runs on a")


def m3():
    head("M3 migrate at the confirmation, the old node's agent does not answer")
    sid = m.new("m3")
    lab.hold("a", "m3")
    m.precreate("b", "m3")
    tmp = lab.create("m3", m.COMPOSE, m.ENV, node="b")["Id"]
    lab.must("DELETE", f"/api/stacks/{tmp}?endpointId={lab.env['b']}")
    lab.d("a", "stop", "pagent")
    check(m.answer(lab.migrate(sid, "b")) == 500, "migrate answers 500")
    lab.d("a", "start", "pagent")
    time.sleep(3)
    m.after(sid, "m3")
    check(lab.stack(sid)["EndpointId"] == lab.env["a"], "the record still points to a, the stack runs on b")
    check(m.answer(lab.migrate(sid, "b")) == 409, "a retry is refused: one more stop is needed")
    check(way_back("m3", m.COMPOSE), "way back: the text stack again, UP on b after one more stop")
    check((m.has("b", "m3", "/data/marker"), lab.running("a", "m3")) == ("a", 0), "volume kept, a still off")
    lab.must("DELETE", f"/api/stacks/{next(s['Id'] for s in lab.must('GET', '/api/stacks') if s['Name'] == 'm3' and s['EndpointId'] == lab.env['b'])}?endpointId={lab.env['b']}")
    check(m.answer(lab.migrate(sid, "b")) == 200, "with the old node's agent back, migrate works")


def m4():
    head("M4 migrate to an environment this Portainer does not have")
    sid = m.new("m4")
    check(m.answer(lab.call("POST", f"/api/stacks/{sid}/migrate", {"EndpointID": 999})) == 404,
          "404: the call works inside one Portainer only")  # fmt: skip
    check(lab.running("a", "m4") == 1, "nothing was touched")


def m5():
    head("M5 the whole sequence with migrate at the confirmation, on a Git stack with a webhook")
    hook = secret(str(uuid.uuid4()))
    push({"docker-compose.yml": m.git_compose("m5-one")}, "m5-one")
    sid = git("m5", {"Webhook": hook})
    begin = time.time()
    set_auto(sid, None)
    m.associate(sid, "a")  # inactive: 2.45's poll skips it
    old = lab.hold("a", "m5")
    m.precreate("b", "m5")
    text = lab.call("GET", f"/api/stacks/{sid}/file")[1]["StackFileContent"]
    tmp = lab.create("m5", text, m.ENV, node="b")["Id"]
    push({"docker-compose.yml": m.git_compose("m5-two")}, "m5-two")
    webhook(hook)
    time.sleep(8)
    check((lab.running("a", "m5"), lab.running("b", "m5")) == (0, 1), "after the switch: b only")
    check([r["id"] for r in lab.ps("a", "m5")] == old, "the old containers are intact")
    say("  the confirmation:")
    lab.must("DELETE", f"/api/stacks/{tmp}?endpointId={lab.env['b']}")
    check(m.answer(lab.migrate(sid, "b")) == 200, "migrate answers 200")
    say(f"  record: {lab.show(lab.stack(sid))}")
    check(lab.stack(sid)["Status"] == 2, "a record made inactive stays inactive although it runs (as S3)")
    before = [r["id"] for r in lab.ps("b", "m5")]
    check(m.answer(m.associate(sid, "b", running=True)) == 200, "associate to its own environment, running")
    check(lab.stack(sid)["Status"] == 1 and [r["id"] for r in lab.ps("b", "m5")] == before,
          "active again, no container touched")  # fmt: skip
    check(set_auto(sid, {"Webhook": hook}) == 200, "the webhook is put back")
    webhook(hook)
    wait(lambda: [r["id"] for r in lab.ps("b", "m5")] != before, 60, "the redeploy on b")
    say(f"  {lab.states('m5')}")
    rows = [x for x in lab.timeline("m5", begin) if x[1] == "a" and x[2] == "start"]
    check(not rows, "no start on a from the suspension to the end")
    check(m.has("b", "m5", "/data/marker") == "a", "named volume kept")


def m6():
    head("M6 what must already be on the target")
    ext = "services:\n  app:\n    image: %s\n    command: %s\n%s"
    lab.d("a", "network", "create", "m6ext")
    net = ext % (APP, m.LOOP, "    networks: [m6ext]\nnetworks:\n  m6ext: {external: true}\n")
    sid = lab.create("m6n", net)["Id"]
    check(m.answer(lab.migrate(sid, "b")) == 500, "an external network missing on b: 500")
    check(lab.running("a", "m6n") == 1, "the source keeps running")
    lab.d("a", "tag", "alpine:3.22", "example/only-on-a:1")
    sid = lab.create("m6i", ext % ("example/only-on-a:1", m.LOOP, ""))["Id"]
    check(m.answer(lab.migrate(sid, "b")) == 500, "a local image missing on b: 500")
    check(lab.running("a", "m6i") == 1, "the source keeps running")


if __name__ == "__main__":
    say(f"Portainer CE {lab.version}, agents {lab.version}, node a Engine 28.0.4, node b 29.10.0")
    failed = []
    try:
        lab.up()
        user = {"username": "user-example", "password": secret("lab-user-" + uuid.uuid4().hex), "role": 2}
        m.USER = lab.must("POST", "/api/users", user)["Id"]
        run("docker", "run", "-d", "--name", f"{lab.p}-git", "--network", lab.net,
            "-e", f"GIT_LAB_LOGIN=lab:{USERPASS}", "-e", "PYTHONWARNINGS=ignore",
            "-v", f"{HERE}/gitserver.sh:/gitserver.sh:ro", "-v", f"{HERE}/gitserver2.py:/gitserver2.py:ro",
            "python:3.13-alpine", "sh", "/gitserver.sh", "/gitserver2.py")  # fmt: skip
        wait(lambda: run("docker", "exec", f"{lab.p}-git", "wget", "-qO-",
             "http://127.0.0.1/cgi-bin/git/app.git/info/refs?service=git-upload-pack"), 90, "git server")  # fmt: skip
        only = sys.argv[2:]
        for fn in (b1, b2, b3, b4, b5, m2, m3, m4, m5, m6):
            if only and fn.__name__ not in only:
                continue
            try:
                fn()
            except Exception as err:  # noqa: BLE001 - a broken check is reported, the rest runs
                failed.append(fn.__name__)
                say(f"  SCRIPT ERROR in {fn.__name__}: {type(err).__name__} {err}")
    finally:
        lab.down()
    say(f"\n{RESULTS['PASS']} PASS, {RESULTS['FAIL']} FAIL, script errors: {failed or 'none'}")
