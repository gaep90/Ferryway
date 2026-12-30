"""Second destination of a stack (phase 3), end to end on node C with its Compose stack, whose
main destination is a local folder and the second one an SFTP server:

- SD1: the copies reach the second destination by themselves, the stack is not touched, and the
  list still shows one line per backup;
- SD2: with the main destination disabled (lost), the second becomes the main one, its copy
  passes a restore test and the next backup goes there;
- SD3: the way back: the old main is chosen as second, gets only what it lacks, and is the main
  one again. The following parts find the stack as it was.
"""

import time
from typing import Any

from backup import BAPP, STEP_UP, Ctx, Node, back_up, started_at, wait_final
from fwe2e import log, wait_for
from restoretest import _ended, _tests


def _second(ctx: Ctx, url: str) -> dict[str, Any]:
    found: dict[str, Any] = ctx.api.call("GET", url)
    return found


def _complete(ctx: Ctx, url: str) -> dict[str, Any]:
    def probe() -> dict[str, Any] | None:
        now = _second(ctx, url)
        assert now["last_reason"] in (None, "repository_busy"), now
        return now if now["missing"] == 0 and now["operation_id"] is None else None

    return wait_for("every copy on the second destination", probe, 300)


def _promote(ctx: Ctx, url: str) -> None:
    ctx.api.call("POST", f"{url}/promote", {"name": BAPP}, {STEP_UP: ctx.totp.next_code()})


def _enable(ctx: Ctx, destination: str, enabled: bool) -> None:
    ctx.api.call(
        "PATCH",
        f"/destinations/{destination}",
        {"enabled": enabled},
        {STEP_UP: ctx.totp.next_code()},
    )


def _copies(ctx: Ctx, stack: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = ctx.api.call("GET", f"/stacks/{stack}/copies")
    return found


def test_second_destination(ctx: Ctx, c: Node) -> None:
    t0 = time.monotonic()
    key = f"compose:{BAPP}"
    stack = ctx.stacks[key]
    url = f"/stacks/{stack}/second-destination"
    main, second = ctx.destination, ctx.sftp_destination
    op = wait_final(ctx, back_up(ctx, key))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
    before, lines = started_at(c.engine, key), len(_copies(ctx, stack))

    ctx.api.call("PUT", url, {"destination_id": second})
    now = _complete(ctx, url)
    assert now["copies"] >= 1 and now["last_success_at"], now
    copies = _copies(ctx, stack)
    assert len(copies) == lines, (len(copies), lines)
    assert copies[0]["other_places"][0]["destination_id"] == second, copies[0]
    assert started_at(c.engine, key) == before, "the second copy touched the stack"
    log(f"SD1: {now['copies']} copies on the second destination, stack untouched")

    _enable(ctx, main, False)
    try:
        _promote(ctx, url)
        link = ctx.api.call("GET", f"/stacks/{stack}/destination")
        assert link["destination_id"] == second, link
        done = len(_tests(ctx, key))
        ctx.api.call("POST", f"/stacks/{stack}/restore-test", expect=202)
        test = _ended(ctx, key, done + 1)
        assert test["outcome"] == "passed" and test["files"], test
        op = wait_final(ctx, back_up(ctx, key))
        assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
        assert _copies(ctx, stack)[0]["destination_id"] == second
    finally:
        _enable(ctx, main, True)
    log("SD2: main destination lost, its replacement restores and takes the next backup")

    wait_for(
        "the main destination's rclone",
        lambda: ctx.api.call("GET", f"/destinations/{main}")["process"] == "running",
        60,
    )
    ctx.api.call("PUT", url, {"destination_id": main})
    assert _second(ctx, url)["missing"] == 1, "only the backup made meanwhile is missing there"
    _complete(ctx, url)
    _promote(ctx, url)
    assert ctx.api.call("GET", f"/stacks/{stack}/destination")["destination_id"] == main
    op = wait_final(ctx, back_up(ctx, key))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
    log(f"SD3: back on the first destination ({time.monotonic() - t0:.0f}s)")
