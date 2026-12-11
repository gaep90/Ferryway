"""Stop/start order of one stack, as the agent will compute it (B1 reference, not product code).

Input (stdin): `docker inspect` JSON array of every container of the stack.
Output: JSON {"start": [...], "stop": [...], "waits": {container: condition}, "warnings": [...]}.

Rules (checked by b1-stop-start-order.sh, log in out/b1.log):
- Only containers running before the operation are stopped and started again.
- Edges come from the Compose label com.docker.compose.depends_on ("service:condition:restart",
  comma-joined) and from HostConfig.NetworkMode "container:<id>" (also recorded by Compose as
  a depends_on entry, but single containers may use it without Compose).
- Start order: topological, ties broken by the original State.StartedAt (oldest first), then
  name. Stop order: the exact reverse.
- A dependency on a container that is not running (one-shot init, already exited) is ignored.
- A cycle is reported and the remaining containers are ordered by StartedAt.
- Before a container starts, every dependency must satisfy its condition:
  service_started -> running; service_healthy -> healthy; network namespace -> running.
"""

import json
import sys


def main() -> None:
    cs = json.load(sys.stdin)
    running = [c for c in cs if c["State"]["Running"]]
    name = {c["Id"]: c["Name"].lstrip("/") for c in cs}
    svc_of = {c["Id"]: (c["Config"]["Labels"] or {}).get("com.docker.compose.service", "") for c in cs}
    by_svc: dict[str, list[str]] = {}
    for c in running:
        if svc_of[c["Id"]]:
            by_svc.setdefault(svc_of[c["Id"]], []).append(c["Id"])
    started = {c["Id"]: c["State"]["StartedAt"] for c in cs}  # RFC 3339 with ns: sorts as text
    deps: dict[str, dict[str, str]] = {c["Id"]: {} for c in running}  # container -> {dep id: condition}
    for c in running:
        label = (c["Config"]["Labels"] or {}).get("com.docker.compose.depends_on", "")
        for entry in filter(None, label.split(",")):
            svc, cond, _restart = (entry.split(":") + ["", ""])[:3]
            for d in by_svc.get(svc, []):
                deps[c["Id"]][d] = cond or "service_started"
        nm = c["HostConfig"].get("NetworkMode", "")
        if nm.startswith("container:"):
            target = nm.split(":", 1)[1]
            for cid in deps:
                if cid == target or name[cid] == target:
                    deps[c["Id"]][cid] = "network_namespace"
    start, warnings = [], []
    left = set(deps)
    while left:
        ready = [c for c in left if not (set(deps[c]) & left)]
        if not ready:
            warnings.append("dependency cycle: " + ", ".join(sorted(name[c] for c in left)))
            ready = list(left)
        ready.sort(key=lambda c: (started[c], name[c]))
        nxt = ready[0]
        start.append(nxt)
        left.remove(nxt)
    waits = {}
    for c in start:
        for d, cond in deps[c].items():
            want = "healthy" if cond == "service_healthy" else "running"
            if waits.get(name[d]) != "healthy":
                waits[name[d]] = want
    print(json.dumps({"start": [name[c] for c in start], "stop": [name[c] for c in reversed(start)],
                      "waits": waits, "not_running": sorted(name[c["Id"]] for c in cs if not c["State"]["Running"]),
                      "warnings": warnings}))


if __name__ == "__main__":
    main()
