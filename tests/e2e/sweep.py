"""P17 collectors of the stage 12 design that the per-part checks do not have (S11), part of
``./dev e2e`` (``backup.py`` runs them after the recovery, before ``check_leaks``).

- Service containers: a thread polls every node engine of the run for containers labelled
  ``io.ferryway.component=service`` (the agent's restic and helper containers, which live only
  while an operation runs) and keeps the ``docker inspect`` of each one it sees. A full run
  must have seen those of a backup and those of a restore; an error of the thread fails the run.
- Agents: ``docker inspect`` of every agent container of the run; each may hold its own
  enrolment token (the pasted command carries it), no other secret and no other node's token.
  Every node of the run must give its inspect and its state files.
- Agent state: every file of each agent's state volume (``/state``: the journal of the backups,
  the restore policy and id stores) except the node's own identity files (``*.pem``: its key
  and certificates). The journal keeps, for days after an operation ended, its entry
  (``journal/<id>.json``) and its log spool (``journal/<id>.log``): both must be there.
- Repository metadata: ``restic snapshots --json`` of the repositories on the SFTP destination
  (the local destination's are read by ``recovery.check_stores``).
- The crawl: every GET route of the central's OpenAPI document as the administrator and as an
  observer created for it, path parameters filled with ids seen in earlier answers. Its answers
  may hold no secret at all, the ones shown once at setup and enrolment and the master key
  included (earlier answers show those by design); they also join the ones ``check_leaks``
  scans. No answer may be a 5xx; on a full run every route must be reached.
"""

import io
import json
import re
import subprocess
import tarfile
import threading
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from fwe2e import Api, E2EError, Engine, Totp, log, new_password
from stage4 import check_no_leak

if TYPE_CHECKING:
    from backup import Ctx

SERVICE_LABEL = "io.ferryway.component=service"
STEP_UP = "X-Ferryway-Totp"
_PARAM = re.compile(r"\{(\w+)(?::\w+)?\}")
# Required query parameters of GET routes; ``{name}`` takes an id the crawl has seen.
CRAWL_QUERY = {
    "/api/v1/restores/targets": {"stack_id": "{stack_id}", "mode": "new_volumes"},
    "/api/v1/schedules/preview": {"time": "02:30", "weekdays": "1"},
    "/api/v1/stacks/{stack_id}/definitions/{version}/diff": {"against": "{version}"},
}
ANY_STATUS = tuple(range(100, 600))


class ServiceInspector:
    """``docker inspect`` of every service container seen on the run's node engines."""

    def __init__(self, ctx: "Ctx", every: float = 0.5) -> None:
        self.ctx = ctx
        self.every = every
        self.seen: dict[str, str] = {}  # "<engine> <container id>" -> inspect JSON
        self.errors: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="service-inspector", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=30)
        if self._thread.is_alive():
            self.errors.append("the thread did not end")

    def check(self, full_run: bool) -> None:
        """The collector worked: no error, and the service containers it should have seen."""
        if self.errors:
            raise E2EError(f"the service container collector failed: {self.errors[:3]}")
        kinds = {is_restore(text) for text in self.seen.values()}
        wanted = {False, True} if full_run else set()
        if not kinds or not wanted <= kinds:
            raise E2EError(
                f"{len(self.seen)} service containers seen, of a backup: {False in kinds}, "
                f"of a restore: {True in kinds}: collector not valid"
            )

    def _engines(self) -> list[Engine]:
        try:
            return [n.engine for n in list(self.ctx.nodes.values())]
        except RuntimeError:  # the dict changed while copied: next round
            return []

    def _run(self) -> None:
        while not self._stop.wait(self.every):
            try:
                self._look()
            except Exception as err:
                self.errors.append(f"{type(err).__name__}: {err}")

    def _look(self) -> None:
        for engine in self._engines():  # one that is down (P6) answers nothing: next round
            ids = engine.docker(
                "ps", "-aq", "--no-trunc", "--filter", f"label={SERVICE_LABEL}", check=False
            ).stdout.split()
            for cid in ids:
                key = f"{engine.label} {cid}"
                if key in self.seen:
                    continue
                out = engine.docker("inspect", cid, check=False)
                if out.returncode == 0 and out.stdout.strip():
                    self.seen[key] = out.stdout


def is_restore(inspect: str) -> bool:
    """A service container of a restore (``LabelRestore`` in agent/internal/restore)."""
    labels = json.loads(inspect)[0]["Config"]["Labels"] or {}
    return bool(labels.get("io.ferryway.restore") == "true")


def agent_inspects(ctx: "Ctx") -> dict[str, str]:
    out: dict[str, str] = {}
    for name, node in ctx.nodes.items():
        out[name] = node.engine.docker("inspect", node.agent).stdout
    return out


def agent_state(node_engine: Engine, agent: str) -> dict[str, bytes]:
    """Files of the agent's state volume, by path, read with ``docker cp`` (the identity files
    ``*.pem`` left out)."""
    data = subprocess.run(  # noqa: S603
        ["docker", "-H", node_engine.host, "cp", f"{agent}:/state", "-"],  # noqa: S607
        capture_output=True,
        check=False,
    ).stdout
    if not data:
        raise E2EError(f"the state volume of {agent} could not be read: scan not valid")
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        names = tar.getnames()
        if not any(n.endswith("/key.pem") for n in names):
            raise E2EError(f"the state volume of {agent} has no key.pem: copy not valid")
        for member in tar.getmembers():
            if member.isfile() and not member.name.endswith(".pem"):
                handle = tar.extractfile(member)
                files[member.name] = handle.read() if handle else b""
    return files


# --- the crawl ----------------------------------------------------------------------------------


def _harvest(body: Any, found: dict[str, list[str]]) -> None:
    """Ids in an answer, by field name (``id``, ``*_id``, ``version``)."""
    if isinstance(body, list):
        for item in body:
            _harvest(item, found)
    elif isinstance(body, dict):
        for key, value in body.items():
            if isinstance(value, dict | list):
                _harvest(value, found)
            elif (
                isinstance(value, str | int)
                and not isinstance(value, bool)
                and (key in ("id", "version") or key.endswith("_id"))
                and str(value) not in found[key]
            ):
                found[key].append(str(value))


def openapi(api: Api) -> dict[str, Any]:
    with urllib.request.urlopen(api.base + "/openapi.json", timeout=30) as resp:  # noqa: S310
        schema = json.loads(resp.read().decode())
    if "paths" not in schema:
        raise E2EError("the central's OpenAPI document has no paths")
    return schema


def crawl(api: Api) -> tuple[dict[str, str], dict[str, int]]:
    """GET every route of the OpenAPI document (as ``test_secrets_suite.crawl``): the URL used
    and the status of each route; a route whose ids no answer gave is not reached (status 0).
    Ids come from the list route above a route, then from any answer of the crawl, then from
    any earlier answer of the run (a closed alert or a round run the lists do not show)."""
    schema = openapi(api)
    routes = sorted(
        p for p, ops in schema["paths"].items() if "get" in ops and p.startswith("/api/v1/")
    )
    by_route: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    anywhere: dict[str, list[str]] = defaultdict(list)
    earlier: dict[str, list[str]] = defaultdict(list)
    earlier_by_route: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for where, text in list(api.answers):
        try:
            body = json.loads(text)
        except ValueError:
            continue
        _harvest(body, earlier)
        method, path = where.split(" ", 1)
        if method == "GET":  # a list route's own ids are named "id"
            _harvest(body, earlier_by_route["/api/v1" + path.split("?")[0]])
    urls: dict[str, str] = {}
    statuses: dict[str, int] = {}
    for _ in range(4):  # nested routes need the ids of the routes above them
        progressed = False
        for route in routes:
            if route in urls:
                continue
            url, chosen = route, {}
            for param in _PARAM.findall(route):
                parent = route.split("/{" + param)[0]
                above = by_route.get(parent, {})
                candidates = (
                    above.get(param)
                    or above.get("id")
                    or anywhere.get(param)
                    or earlier.get(param)
                    or earlier_by_route.get(parent, {}).get("id")
                )
                if not candidates:
                    break
                chosen[param] = candidates[0]
                url = _PARAM.sub(candidates[0], url, count=1)
            else:
                query = {}
                for key, value in CRAWL_QUERY.get(route, {}).items():
                    if value.startswith("{"):
                        name = value[1:-1]
                        listed = by_route.get(f"/api/v1/{name.removesuffix('_id')}s", {})
                        seen = [chosen[name]] if name in chosen else []
                        seen = seen or anywhere.get(name) or listed.get("id") or []
                        if not seen:
                            continue
                        value = seen[0]
                    query[key] = value
                path = url.removeprefix("/api/v1")
                if query:
                    path += "?" + urllib.parse.urlencode(query)
                text = api.call("GET", path, expect=ANY_STATUS, raw=True)
                status = api.last_status
                urls[route], statuses[route] = path, status
                progressed = True
                try:
                    body = json.loads(text) if text else None
                except ValueError:
                    body = None
                _harvest(body, by_route[route])
                _harvest(body, anywhere)
        if not progressed:
            break
    return urls, {**statuses, **dict.fromkeys(set(routes) - set(urls), 0)}


def observer(ctx: "Ctx") -> Api:
    """An observer created and signed in for the crawl."""
    password = new_password()
    name = "observer-sweep"
    ctx.api.call(
        "POST",
        "/users",
        {"username": name, "password": password, "role": "observer"},
        {STEP_UP: ctx.totp.next_code()},
    )
    obs = Api(ctx.api.base)
    started = obs.call("POST", "/auth/login", {"username": name, "password": password})
    secret = urllib.parse.parse_qs(urllib.parse.urlsplit(started["otpauth"]).query)["secret"][0]
    code = Totp(secret).next_code()
    obs.call("POST", "/auth/mfa", {"challenge_id": started["challenge_id"], "code": code})
    ctx.secrets.append(password)
    return obs


def check_crawled(answers: list[tuple[str, str]], values: list[str]) -> None:
    """No secret in the crawl's answers; the definition note only in the definition views."""
    from backup import DEFINITION_NOTE, DEFINITION_VIEW

    without_note = [v for v in values if v != DEFINITION_NOTE]
    for where, text in answers:
        view = DEFINITION_VIEW.match(where)
        check_no_leak(f"the crawled answer of {where}", text, without_note if view else values)


def crawl_both(ctx: "Ctx", full_run: bool) -> None:
    from backup import leak_values

    first = len(ctx.api.answers)
    urls, statuses = crawl(ctx.api)
    crawled = ctx.api.answers[first:]
    errors = {r: s for r, s in statuses.items() if s >= 500}
    assert not errors, f"5xx answers in the crawl: {errors}"
    unreached = sorted(r for r, s in statuses.items() if s == 0)
    reached = [r for r, s in statuses.items() if s]
    ok = sum(statuses[r] == 200 for r in reached)
    if full_run:
        assert not unreached, f"routes the crawl did not reach: {unreached}"
        assert ok >= len(reached) * 2 // 3, statuses
    obs = observer(ctx)
    for route, path in urls.items():
        obs.call("GET", path, expect=ANY_STATUS, raw=True)
        status = obs.last_status
        assert status < 500, (route, status)
    crawled += obs.answers
    ctx.api.answers += obs.answers
    check_crawled(crawled, leak_values(ctx))  # the observer's password included
    log(
        f"crawl: {len(reached)} GET routes as admin ({ok} answered 200) and as observer, no "
        f"secret in {len(crawled)} answers" + (f"; not reached: {unreached}" if unreached else "")
    )


# --- the sweep ----------------------------------------------------------------------------------


def run(ctx: "Ctx", inspector: ServiceInspector, full_run: bool) -> None:
    """Every collector above, for every planted or derived secret of the run; the enrolment
    tokens are allowed only in their own agent's inspect."""
    from backup import BSINGLE, RESTIC, leak_values, restic

    crawl_both(ctx, full_run)
    values = leak_values(ctx)
    inspector.stop()
    inspector.check(full_run)
    for key, text in inspector.seen.items():
        check_no_leak(f"the inspect of service container {key}", text, values)
    tokens = ctx.enrolment_tokens
    inspects = agent_inspects(ctx)
    if len(inspects) < 2:
        raise E2EError(f"only {len(inspects)} agent containers to inspect: collector not valid")
    for name, text in inspects.items():
        own = tokens.get(name)
        if own is not None and own not in text:
            raise E2EError(f"the inspect of {name}'s agent lacks its token: collector not valid")
        others = [v for v in values if v != own]
        check_no_leak(f"the inspect of {name}'s agent", text, others)
    files = []
    for name, node in ctx.nodes.items():
        state = agent_state(node.engine, node.agent)
        if not state:
            raise E2EError(f"no state file of {name}'s agent: collector not valid")
        for path, data in state.items():
            check_no_leak(f"{path} in the state volume of {name}'s agent", data, values)
            files.append(path)
    spools = [p for p in files if "/journal/" in p and p.endswith(".log")]
    entries = [p for p in files if "/journal/" in p and p.endswith(".json")]
    if not spools or not entries:
        raise E2EError("no journal entry or log spool in the agents' state: collector not valid")
    sftp_repos = [r for k, r in ctx.repos.items() if k == f"container:{BSINGLE}"]
    for repo in sftp_repos:
        out = restic(ctx, repo, f"{RESTIC} snapshots --json", sftp=True)
        assert json.loads(out), f"no snapshot in the SFTP repository {repo}: scan not valid"
        check_no_leak(f"the snapshots of SFTP repository {repo}", out, values)
    log(
        f"P17 sweep: {len(inspector.seen)} service containers, {len(inspects)} agents "
        f"(inspect), {len(files)} state files ({len(entries)} journal entries, {len(spools)} log "
        f"spools), {len(sftp_repos)} SFTP repositories: no secret"
    )
