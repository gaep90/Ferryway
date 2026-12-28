"""Automatic restore test (phase 3), end to end on node C with its Compose stack:

- RT1: with the maintenance window just opened, a test starts by itself, passes with every file of
  the copy, leaves no volume behind and never touches the stack;
- RT2: a pack of the copy damaged on the destination: "test now" fails, the critical alert opens
  and no volume stays; with the pack put back the next test passes and closes the alert.

:func:`switch_off` keeps the automatic test out of the other parts (it would take the node on the
days after a window).
"""

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from backup import (
    BAPP,
    Ctx,
    Node,
    back_up,
    in_backup_folder,
    repository_of,
    started_at,
    wait_final,
)
from backup import ROOT as REPO_ROOT
from fwe2e import log, wait_for

PREFIX = "ferryway-test-"
SAVED = "/b/fw-e2e-saved-pack"


def switch_off(ctx: Ctx) -> None:
    ctx.api.call("PUT", "/settings/restore-test", {"enabled": False, "interval_days": 30})


def _tests(ctx: Ctx, key: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = ctx.api.call("GET", f"/stacks/{ctx.stacks[key]}/restore-tests")
    return found


def _ended(ctx: Ctx, key: str, count: int) -> dict[str, Any]:
    """The newest test once it is the ``count``-th and has an outcome."""

    def probe() -> dict[str, Any] | None:
        found = _tests(ctx, key)
        return found[0] if len(found) >= count and found[0]["outcome"] != "open" else None

    return wait_for("the outcome of the restore test", probe, 240)


def _alert_open(ctx: Ctx) -> bool:
    found = ctx.api.call("GET", "/alerts?state=open&limit=200")
    return any(a["event"] == "restore_test_failed" for a in found["items"])


def _volumes(c: Node) -> set[str]:
    return set(c.engine.docker("volume", "ls", "-q").stdout.split())


def test_restore_test(ctx: Ctx, c: Node) -> None:
    t0 = time.monotonic()
    key = f"compose:{BAPP}"
    op = wait_final(ctx, back_up(ctx, key))
    assert op["state"] == "succeeded", (op["state"], op["failure_reason"])
    before, volumes = started_at(c.engine, key), _volumes(c)

    opened = datetime.now(UTC) - timedelta(minutes=2)
    window = {"weekday": opened.weekday(), "at": opened.strftime("%H:%M")}
    ctx.api.call("PUT", "/maintenance/window", window)
    ctx.api.call("PUT", "/settings/restore-test", {"enabled": True, "interval_days": 30})
    # Other stacks have copies too: the one it picks is random among those never tested.
    by_itself = wait_for(
        "a restore test that starts by itself",
        lambda: next(
            (
                (k, tests[0])
                for k in ctx.stacks
                if (tests := _tests(ctx, k)) and tests[0]["outcome"] != "open"
            ),
            None,
        ),
        240,
    )
    picked, test = by_itself
    assert test["requested_by"] == "system" and test["outcome"] == "passed", test
    assert test["files"] and test["bytes"], test
    switch_off(ctx)
    log(f"RT1: a test of {picked} started by itself and passed: {test['files']} files")

    done = len(_tests(ctx, key))
    ctx.api.call("POST", f"/stacks/{ctx.stacks[key]}/restore-test", expect=202)
    test = _ended(ctx, key, done + 1)
    assert test["outcome"] == "passed", test
    assert _volumes(c) == volumes, _volumes(c) ^ volumes
    assert started_at(c.engine, key) == before, "the test touched the stack"
    log(f"RT1: {test['files']} files of {BAPP} restored and compared, no volume left")

    data = f"/b/{REPO_ROOT}/repos/{repository_of(ctx, key)}/data"
    pack = in_backup_folder(
        ctx, f"find {data} -type f -exec stat -c '%s %n' {{}} + | sort -n | tail -n 1"
    ).split()[1]
    in_backup_folder(
        ctx,
        f"cp -p {pack} {SAVED} && chmod u+w {pack} && "
        f"dd if=/dev/zero of={pack} bs=1 seek=2000 count=64 conv=notrunc",
        write=True,
    )
    try:
        ctx.api.call("POST", f"/stacks/{ctx.stacks[key]}/restore-test", expect=202)
        test = _ended(ctx, key, done + 2)
        assert (test["outcome"], test["reason"]) == ("failed", "restic"), test
        assert _alert_open(ctx), "no alert for the failed test"
        assert _volumes(c) == volumes, _volumes(c) ^ volumes
    finally:
        in_backup_folder(ctx, f"cp -p {SAVED} {pack} && rm {SAVED}", write=True)
    ctx.api.call("POST", f"/stacks/{ctx.stacks[key]}/restore-test", expect=202)
    test = _ended(ctx, key, done + 3)
    assert test["outcome"] == "passed" and not _alert_open(ctx), test
    assert not any(v.startswith(PREFIX) for v in _volumes(c))
    took = time.monotonic() - t0
    log(f"RT2: damaged copy found and alerted, closed by the next test ({took:.0f}s)")
