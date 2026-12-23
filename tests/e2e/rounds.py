"""End-to-end checks of the backup rounds (stage 8), part of ``./dev e2e`` (``backup.py``).

Acceptance tests of phase 1 closed here, on the backup test's nodes and fixtures:

- P4, scheduled part: a round at a real wall-clock minute stops each stack, copies it (copy
  kind ``scheduled``), restarts it and records the downtime.
- P11: the two stacks of node C in that round never work together: their stop-to-start
  windows (Docker events) do not overlap, while node D's stack, in the same round, overlaps
  node C's (positive control: the measurement can see an overlap).
- The heartbeat: the success address is called once when every stack succeeded, never the
  failure address. A small HTTP listener in the runner records the calls.
- P10: the central (app and proxy) stopped across the time of a second round: when it is
  back, the run is recorded ``skipped`` (``central_off``), the ``round_skipped`` alert is
  open, the failure address is called once and the success address never; the round is not
  started late.
- Stage 9 after the round: the retention forget that follows a round removes the older copy
  of the same day (the P4 copy), checked with plain restic.

The ping addresses carry a random token: they are secrets (stage 8 design, Resolved 16) and
are added to the values that must never appear in an API answer or a log.
"""

import json
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from backup import (
    BAPP,
    BAPP_VOLUME,
    BSINGLE,
    DSINGLE,
    RESTIC,
    Ctx,
    Node,
    keep_writing,
    repository_of,
    restic,
    running_since,
    stack_containers,
    start_central,
    started_at,
    throttle,
    wait_final,
    wait_nodes_connected,
)
from fwe2e import E2EError, Engine, log, wait_for

PING_PORT = 8099
ROUND_BYTES = 12 * 1024 * 1024  # about 24 s per copy at the slowed rate
RUN_FINAL = ("succeeded", "partial", "failed", "cancelled", "skipped")
ALL_DAYS = list(range(7))  # a run near midnight UTC falls on the next day


class PingListener:
    """HTTP listener on the runner's address in the test network; counts GET requests by path.
    The central reaches it as ``http://<runner address>:8099/<token>``."""

    def __init__(self, address: str) -> None:
        self.address = address
        self.calls: dict[str, int] = {}
        lock = threading.Lock()
        calls = self.calls

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with lock:
                    calls[self.path] = calls.get(self.path, 0) + 1
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format: str, *args: Any) -> None:
                pass  # the paths are secrets

        self.server = ThreadingHTTPServer((address, PING_PORT), Handler)
        threading.Thread(target=self.server.serve_forever, name="ping", daemon=True).start()

    def new_url(self, ctx: Ctx) -> tuple[str, str]:
        """A fresh address (path = random token); both are added to the hidden values."""
        token = "e2e-ping-" + secrets.token_urlsafe(18)
        url = f"http://{self.address}:{PING_PORT}/{token}"
        ctx.hidden += [token, url]
        return url, f"/{token}"

    def count(self, path: str) -> int:
        return self.calls.get(path, 0)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def round_time(lead: float) -> str:
    """``HH:MM`` (UTC) of the first whole minute at least ``lead`` seconds from now."""
    at = datetime.now(UTC) + timedelta(seconds=lead + 60)
    return at.replace(second=0, microsecond=0).strftime("%H:%M")


def create_round(
    ctx: Ctx, name: str, keys: list[str], ok_url: str, fail_url: str, lead: float
) -> dict[str, Any]:
    body = {
        "name": name,
        "time": round_time(lead),
        "weekdays": ALL_DAYS,
        "time_zone": "UTC",
        "enabled": True,
        "stack_ids": [ctx.stacks[k] for k in keys],
        "ping_success_url": ok_url,
        "ping_failure_url": fail_url,
    }
    out: dict[str, Any] = ctx.api.call("POST", "/schedules", body)
    assert out["ping_success_set"] and out["ping_failure_set"], out
    assert [i["stack_id"] for i in out["items"]] == body["stack_ids"], out["items"]
    assert out["next_run_at"], out
    log(f"round {name!r} at {body['time']} UTC with {len(keys)} stacks")
    return out


def at_of(schedule: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(schedule["next_run_at"])


def runs(ctx: Ctx, schedule_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = ctx.api.call("GET", f"/schedules/{schedule_id}/runs")
    return out


def disable(ctx: Ctx, schedule_id: str) -> None:
    ctx.api.call("PATCH", f"/schedules/{schedule_id}", {"enabled": False})


def down_window(engine: Engine, key: str, since: float) -> tuple[float, float, list[str]]:
    """(first stop, last start, actions) of a stack's containers since ``since``, from the
    engine's Docker events (seconds since the epoch)."""
    if key.startswith("compose:"):
        filt = f"label=com.docker.compose.project={key.removeprefix('compose:')}"
    else:
        filt = f"container={key.removeprefix('container:')}"
    out = engine.docker(
        "events", "--since", f"{since:.0f}", "--until", f"{time.time():.0f}",
        "--filter", "type=container", "--filter", filt,
        "--filter", "event=stop", "--filter", "event=start",
        "--format", "{{.TimeNano}} {{.Actor.Attributes.name}} {{.Action}}",
    ).stdout  # fmt: skip
    events = [line.split(" ", 2) for line in out.splitlines() if line]
    stops = [int(t) / 1e9 for t, _, a in events if a == "stop"]
    starts = [int(t) / 1e9 for t, _, a in events if a == "start"]
    if not stops or not starts:
        raise E2EError(f"no stop/start events of {key}: {events}")
    return min(stops), max(starts), [f"{n} {a}" for _, n, a in events]


def check_round(ctx: Ctx, c: Node, d: Node, listener: PingListener) -> None:
    """P4 (scheduled part), P11 and the success heartbeat, in one round of three stacks: two
    on node C (in this order), one on node D."""
    bapp, bsingle, dsingle = f"compose:{BAPP}", f"container:{BSINGLE}", f"container:{DSINGLE}"
    where = {bapp: c, bsingle: c, dsingle: d}
    volumes = {bapp: BAPP_VOLUME, bsingle: f"{BSINGLE}-data", dsingle: f"{DSINGLE}-data"}
    p4_copy = next(
        cp for cp in ctx.api.call("GET", f"/stacks/{ctx.stacks[bapp]}/copies")
        if cp["status"] == "ok" and cp["kind"] == "manual"
    )  # fmt: skip
    for key, node in where.items():
        keep_writing(node.engine, volumes[key], ROUND_BYTES)
    throttle(c.engine)
    throttle(d.engine)
    before = {key: started_at(node.engine, key) for key, node in where.items()}
    since = time.time() - 1
    ok_url, ok_path = listener.new_url(ctx)
    fail_url, fail_path = listener.new_url(ctx)
    schedule = create_round(ctx, "fw-e2e-round", [bapp, bsingle, dsingle], ok_url, fail_url, 30)
    at = at_of(schedule)

    def finished() -> dict[str, Any] | None:
        found = runs(ctx, schedule["id"])
        return found[0] if found and found[0]["status"] in RUN_FINAL else None

    wait = (at - datetime.now(UTC)).total_seconds() + 420
    run = wait_for("the scheduled run to finish", finished, wait, every=2)
    throttle(c.engine, on=False)
    throttle(d.engine, on=False)
    detail = ctx.api.call("GET", f"/schedule-runs/{run['id']}")
    states = [(i["stack_name"], i["state"], i["reason"]) for i in detail["items"]]
    assert run["status"] == "succeeded" and run["trigger"] == "scheduled", (run, states)
    assert datetime.fromisoformat(run["planned_at"]) == at, (run["planned_at"], at)
    started = datetime.fromisoformat(run["started_at"])
    assert timedelta(0) <= started - at < timedelta(seconds=30), (run["started_at"], at)
    assert run["succeeded"] == 3 and not run["failed"] and not run["skipped"], run
    lanes = {lane["node_id"]: lane for lane in detail["lanes"]}
    assert set(lanes) == {c.id, d.id}, detail["lanes"]

    # P4, scheduled part: every stack stopped, copied, restarted; downtime recorded.
    by_stack = {i["stack_id"]: i for i in detail["items"]}
    for key, node in where.items():
        item = by_stack[ctx.stacks[key]]
        op = wait_final(ctx, item["operation_id"])  # the central's metadata step may still run
        assert op["state"] == "succeeded" and op["copy_kind"] == "scheduled", (key, op["state"])
        steps = {s["name"]: s["state"] for s in op["steps"]}
        for step in ("hot", "stop", "copy", "start", "health", "metadata"):
            assert steps.get(step) == "done", (key, steps)
        copy = op["copy"]
        assert copy and copy["status"] == "ok" and copy["complete"], (key, copy, op["steps"])
        assert op["downtime_ms"] and op["downtime_ms"] > 0, (key, op["downtime_ms"])
        assert item["downtime_s"] is not None and item["complete"] is True, (key, item)
        listed = next(
            cp for cp in ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/copies")
            if cp["id"] == copy["id"]
        )  # fmt: skip
        assert listed["kind"] == "scheduled" and listed["downtime_ms"] == op["downtime_ms"]
        assert running_since(node.engine, key, before[key]), stack_containers(node.engine, key)
    log(f"P4 (scheduled): round run at {at:%H:%M} UTC, 3 stacks stopped, copied and restarted")

    # P11: node C's two stacks never down together; node D's overlaps node C's.
    wa, wb, wd = (down_window(where[k].engine, k, since) for k in (bapp, bsingle, dsingle))
    for key, window in ((bapp, wa), (bsingle, wb), (dsingle, wd)):
        names = sorted(before[key])
        actions = sorted(window[2])
        expected = sorted([f"{n} stop" for n in names] + [f"{n} start" for n in names])
        assert actions == expected, (key, actions)
    assert wa[1] <= wb[0], f"node C's stacks overlapped: {wa[:2]} and {wb[:2]}"
    overlap = min(wd[1], wa[1]) - max(wd[0], wa[0])
    assert overlap > 0, f"node D's stack did not overlap node C's first: {wd[:2]} {wa[:2]}"
    order = [i["stack_id"] for i in detail["items"] if i["lane_id"] == lanes[c.id]["id"]]
    assert order == [ctx.stacks[bapp], ctx.stacks[bsingle]], order
    log(
        f"P11: node C's stacks one after the other ({wb[0] - wa[1]:.1f}s apart), node D's "
        f"overlapped node C's by {overlap:.1f}s"
    )

    # Heartbeat: success address once, failure address never.
    wait_for("the success ping", lambda: listener.count(ok_path) >= 1, 120, every=1)
    run = runs(ctx, schedule["id"])[0]
    assert run["ping_kind"] == "success" and run["ping_status"] == "sent", run
    assert listener.count(ok_path) == 1 and listener.count(fail_path) == 0, listener.calls
    summaries = [
        a
        for state in ("open", "closed")
        for a in ctx.api.call("GET", f"/alerts?state={state}&limit=200")["items"]
        if a["event"] == "round_summary" and "fw-e2e-round" in json.dumps(a["params"])
    ]
    assert len(summaries) == 1, summaries
    log("heartbeat: success address called once, failure address never; one round summary")

    # Stage 9: the forget after the round removes the P4 copy (older copy of the same day).
    def forgotten() -> bool:
        # A forgotten copy leaves the stack's list of copies (or shows as ``forgotten``).
        copies = ctx.api.call("GET", f"/stacks/{ctx.stacks[bapp]}/copies")
        return all(cp["id"] != p4_copy["id"] or cp["status"] == "forgotten" for cp in copies)

    if datetime.fromisoformat(p4_copy["created_at"]).date() != at.date():
        # Around midnight (UTC, the installation zone) the copies fall on two days: the daily
        # rule keeps both.
        log("retention: the P4 copy and the round's copy are on two days; forget not checked")
        disable(ctx, schedule["id"])
        return
    try:
        wait_for("the P4 copy forgotten after the round", forgotten, 180, every=2)
    except E2EError:
        sid = ctx.stacks[bapp]
        ops = ctx.api.call("GET", f"/operations?stack_id={sid}")["items"]
        jobs = [
            (o["type"], o["state"], o["failure_reason"], o["detail"])
            for o in ops
            if o["type"] not in ("backup", "inventory", "definition_read")
        ]
        copies = [
            (cp["kind"], cp["status"], cp["retention_state"], cp["retention_reasons"])
            for cp in ctx.api.call("GET", f"/stacks/{sid}/copies")
        ]
        raise E2EError(f"P4 copy not forgotten: jobs {jobs}, copies {copies}") from None
    repo = repository_of(ctx, bapp)
    ids = {s["id"] for s in json.loads(restic(ctx, repo, f"{RESTIC} snapshots --json"))}
    assert p4_copy["data_snapshot_id"] not in ids, "the forgotten copy is still in restic"
    assert by_stack[ctx.stacks[bapp]]["operation_id"], "round copy"
    log("retention: the round's forget removed the older copy of the day (checked with restic)")
    disable(ctx, schedule["id"])


def check_p10(ctx: Ctx, c: Node, d: Node, listener: PingListener) -> None:
    """P10: the central off at the time of the round."""
    key = f"container:{BSINGLE}"
    ok_url, ok_path = listener.new_url(ctx)
    fail_url, fail_path = listener.new_url(ctx)
    schedule = create_round(ctx, "fw-e2e-round-off", [key], ok_url, fail_url, 45)
    at = at_of(schedule)
    stopped_at = datetime.now(UTC)
    ctx.stack.compose("stop", "-t", "10", "app", "caddy")
    assert datetime.now(UTC) < at - timedelta(seconds=5), "the central stopped too late"
    log(f"P10: central stopped before the round time {at:%H:%M:%S} UTC")
    # The round's minute must pass with the central off (a wall-clock wait by nature).
    time.sleep(max(0.0, (at - datetime.now(UTC)).total_seconds() + 20))
    start_central(ctx)
    log("P10: central started again after the round time")

    def skipped() -> dict[str, Any] | None:
        found = runs(ctx, schedule["id"])
        return found[0] if found and found[0]["status"] == "skipped" else None

    run = wait_for("the round recorded skipped", skipped, 60, every=1)
    assert run["reason"] == "central_off" and run["started_at"] is None, run
    assert datetime.fromisoformat(run["planned_at"]) == at, (run["planned_at"], at)
    assert len(runs(ctx, schedule["id"])) == 1, runs(ctx, schedule["id"])

    def alerted() -> dict[str, Any] | None:
        for a in ctx.api.call("GET", "/alerts?state=open&limit=200")["items"]:
            if a["event"] == "round_skipped" and "fw-e2e-round-off" in json.dumps(a["params"]):
                return dict(a)
        return None

    alert = wait_for("the round_skipped alert", alerted, 60, every=1)
    wait_for("the failure ping", lambda: listener.count(fail_path) >= 1, 150, every=1)
    wait_nodes_connected(ctx, [c, d])
    # Not recovered: no backup of the round's stack was started after the central came back.
    ops = ctx.api.call("GET", f"/operations?stack_id={ctx.stacks[key]}&type=backup")["items"]
    late = [o["id"] for o in ops if datetime.fromisoformat(o["created_at"]) > stopped_at]
    assert not late, f"a backup started after the missed round: {late}"
    assert listener.count(fail_path) == 1 and listener.count(ok_path) == 0, listener.calls
    log(
        f"P10: run skipped (central_off), alert {alert['event']} open, failure address called "
        "once, success address never, nothing started late"
    )
    disable(ctx, schedule["id"])


def test_rounds(ctx: Ctx, c: Node, d: Node) -> None:
    assert ctx.stack.relay is not None
    listener = PingListener(ctx.stack.relay.address)
    try:
        t0 = time.monotonic()
        check_round(ctx, c, d, listener)
        check_p10(ctx, c, d, listener)
        log(f"rounds checks took {time.monotonic() - t0:.0f}s")
    finally:
        listener.close()
