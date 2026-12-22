"""A cancelled child-process call (central shutdown, a stopped operation) stops and reaps its
child before the cancellation goes on: never a program left running with its pipes open."""

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ferryway_central.destinations import rclone
from ferryway_central.maintenance import restic as maintenance
from ferryway_central.recovery.restic import RepositoryLocation
from ferryway_central.recovery.restic import Restic as RecoveryRestic
from ferryway_central.restic import ResticError, ResticProcess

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


# --- pipes ----------------------------------------------------------------------------------

HELD = (
    '#!/bin/sh\nsleep 30 &\necho $! > "{pid}.child"\n'
    'echo $$ > "{pid}.tmp" && mv "{pid}.tmp" "{pid}"\nexec sleep 30\n'
)
"""The child keeps the pipes of the killed program open."""
FLOOD = '#!/bin/sh\necho $$ > "{pid}.tmp" && mv "{pid}.tmp" "{pid}"\nexec cat /dev/zero\n'
"""Never stops writing: the pipes are full when the program is killed."""


def open_pipes() -> set[str]:
    out = set()
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if target.startswith("pipe:"):
            out.add(target)
    return out


def _callers(program: Path, timeout: float) -> dict[str, Callable[[], Awaitable[object]]]:
    location = RepositoryLocation("/srv/repo-example", "repo-example")
    return {
        "restic": lambda: ResticProcess(
            "/srv/repo-example", {}, program=str(program), timeout=timeout
        ).run("snapshots"),
        "rclone": lambda: rclone.run(program, [], {"PATH": "/usr/bin:/bin"}, timeout=timeout),
        "recovery": lambda: RecoveryRestic(
            location, "test-only-password", binary=str(program), timeout=timeout
        ).run("snapshots"),
        "maintenance": lambda: maintenance.run(
            maintenance.Command(str(program), [], {"PATH": "/usr/bin:/bin"}),
            "snapshots",
            timeout=timeout,
        ),
    }


@pytest.mark.parametrize("script", [HELD, FLOOD], ids=["held", "flood"])
@pytest.mark.parametrize("caller", ["restic", "rclone", "recovery", "maintenance"])
async def test_a_cancelled_call_leaves_no_pipe_open(
    tmp_path: Path, caller: str, script: str
) -> None:
    """``Process.wait()`` returns at the exit, not when the pipes close: with a pipe still held
    by a child, asyncio never closed them (the transport was then collected "unclosed",
    ``returncode=-9``, both pipes open)."""
    pid_file = tmp_path / "pid"
    program = tmp_path / "program"
    program.write_text(script.format(pid=pid_file))
    program.chmod(0o755)
    before = open_pipes()
    try:
        pid = await cancel_while_running(_callers(program, 60)[caller], pid_file)
        assert gone(pid)
        assert open_pipes() <= before
    finally:
        _reap_child(tmp_path)


@pytest.mark.parametrize("turns", range(2, 10))
@pytest.mark.parametrize("caller", ["restic", "rclone", "recovery", "maintenance"])
async def test_a_call_cancelled_while_it_starts_leaves_no_pipe_open(
    tmp_path: Path, caller: str, turns: int
) -> None:
    """The program runs before ``create_subprocess_exec`` returns: asyncio connects its pipes over
    some passes of the loop, and a cancellation in between closed only those connected so far.
    (The program starts in the second pass; plain ``create_subprocess_exec`` left a pipe open when
    cancelled in passes 1 to 4.)"""
    pid_file = tmp_path / "pid"
    program = tmp_path / "program"
    program.write_text(HELD.format(pid=pid_file))
    program.chmod(0o755)
    before = open_pipes()
    try:
        task = asyncio.create_task(_run(_callers(program, 60)[caller]))
        for _ in range(turns):
            await asyncio.sleep(0)
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)  # the loop must not go on
        pid = int(pid_file.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert gone(pid)
        assert open_pipes() <= before
    finally:
        _reap_child(tmp_path)


async def test_a_call_past_its_timeout_leaves_no_pipe_open(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    program = tmp_path / "program"
    program.write_text(HELD.format(pid=pid_file))
    program.chmod(0o755)
    before = open_pipes()
    try:
        with pytest.raises(ResticError) as err:
            await _callers(program, 1)["restic"]()
        assert err.value.code == "timeout"
        assert open_pipes() <= before
    finally:
        _reap_child(tmp_path)


async def test_a_second_cancellation_still_closes_the_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown cancels again while the first cancellation waits for the killed child."""
    pid_file = tmp_path / "pid"
    program = tmp_path / "program"
    program.write_text(HELD.format(pid=pid_file))
    program.chmod(0o755)
    waiting, started = asyncio.Event(), asyncio.Event()
    real = asyncio.subprocess.Process.communicate

    async def communicate(self: asyncio.subprocess.Process, input: bytes | None = None) -> Any:
        started.set()  # the start of the program is over: its cancellation is asyncio's own
        return await real(self, input)

    async def never(self: asyncio.subprocess.Process) -> int:
        waiting.set()
        await asyncio.Event().wait()
        return 0

    before = open_pipes()
    monkeypatch.setattr(asyncio.subprocess.Process, "communicate", communicate)
    task = asyncio.create_task(_run(_callers(program, 60)["restic"]))
    try:
        async with asyncio.timeout(10):
            await started.wait()
            while not pid_file.exists():
                await asyncio.sleep(0.01)
            monkeypatch.setattr(asyncio.subprocess.Process, "wait", never)
            task.cancel()
            await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert open_pipes() <= before
        async with asyncio.timeout(10):  # nobody waits for it, the loop still reaps it
            while not gone(int(pid_file.read_text())):
                await asyncio.sleep(0.01)
    finally:
        _reap_child(tmp_path)


async def test_a_second_cancellation_while_it_starts_closes_the_pipes(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    program = tmp_path / "program"
    program.write_text(HELD.format(pid=pid_file))
    program.chmod(0o755)
    before = open_pipes()
    try:
        task = asyncio.create_task(_run(_callers(program, 60)["restic"]))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)  # the loop must not go on
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(10):
            while not gone(int(pid_file.read_text())) or not open_pipes() <= before:
                await asyncio.sleep(0.01)
    finally:
        _reap_child(tmp_path)


async def _run(call: Callable[[], Awaitable[object]]) -> object:
    return await call()


def _reap_child(tmp_path: Path) -> None:
    """The background ``sleep`` of :data:`HELD` (this test's own process)."""
    child = tmp_path / "pid.child"
    if child.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(child.read_text()), signal.SIGKILL)
