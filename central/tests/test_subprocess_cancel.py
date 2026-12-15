"""A cancelled child-process call (central shutdown, a stopped operation) stops and reaps its
child before the cancellation goes on: never a program left running with its pipes open."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from ferryway_central.destinations import rclone
from ferryway_central.restic import ResticProcess

SCRIPT = '#!/bin/sh\necho $$ > "{pid}.tmp" && mv "{pid}.tmp" "{pid}"\nexec sleep 30\n'


def slow_program(tmp_path: Path) -> tuple[Path, Path]:
    """A program that writes its pid, then runs for 30 s."""
    pid_file = tmp_path / "pid"
    program = tmp_path / "slow"
    program.write_text(SCRIPT.format(pid=pid_file))
    program.chmod(0o755)
    return program, pid_file


def gone(pid: int) -> bool:
    """True once the process has exited and been reaped (a zombie still answers signal 0)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def cancel_while_running(call: Callable[[], Awaitable[object]], pid_file: Path) -> int:
    task = asyncio.create_task(call())
    for _ in range(500):
        if pid_file.exists():
            break
        await asyncio.sleep(0.01)
    pid = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return pid


async def test_cancelled_rclone_run_reaps_the_child(tmp_path: Path) -> None:
    program, pid_file = slow_program(tmp_path)
    env = {"PATH": "/usr/bin:/bin"}
    pid = await cancel_while_running(lambda: rclone.run(program, [], env, timeout=60), pid_file)
    assert gone(pid)


async def test_cancelled_restic_run_stops_and_reaps_restic(tmp_path: Path) -> None:
    program, pid_file = slow_program(tmp_path)
    restic = ResticProcess("/srv/repo-example", {}, program=str(program), timeout=60)
    pid = await cancel_while_running(lambda: restic.run("snapshots"), pid_file)
    assert gone(pid)
