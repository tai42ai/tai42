"""The kit's holder start: a holder kept outlives its creator; one that reports a failed step raises it; one whose
creator is gone before it is kept is left nowhere."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxError

from tai42_kit.process_testing import kill_process, process_is_gone
from tai42_kit.sandbox import ComputeHolder, holder_start, start_holder
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from .holder_program import HOLDER_PROGRAM, KEEP, READY

_CREATOR = Path(__file__).with_name("holder_creator.py")

_FAILED_STEP = "set the compute up: refused"


def _created(how: str) -> tuple[subprocess.Popen[bytes], int]:
    """A creator started as :mod:`holder_creator` ``how``, and the pid of the holder it started."""
    creator = subprocess.Popen([sys.executable, str(_CREATOR), how], stdout=subprocess.PIPE)
    assert creator.stdout is not None
    with creator.stdout:
        return creator, int(creator.stdout.readline())


async def _start(*program_args: str, holder_pid: Callable[[int], int] = lambda pid: pid) -> None:
    await start_holder(
        [sys.executable, str(HOLDER_PROGRAM), *program_args],
        env={},
        holder_pid=holder_pid,
        name="the holder",
        ready_line=READY,
        keep_line=KEEP,
    )


async def test_a_holder_that_reports_ready_and_is_kept_outlives_its_creator_in_a_session_of_its_own() -> None:
    creator, holder = _created("keep")
    try:
        assert creator.wait(timeout=WAIT_TIMEOUT_S) == 0
        assert ComputeHolder.of_process(holder).stands()
        assert os.getsid(holder) == holder
    finally:
        kill_process(holder)
    assert await process_is_gone(holder)


async def test_a_holder_that_reports_a_failed_step_raises_what_it_said() -> None:
    with pytest.raises(SandboxError, match=rf"^{_FAILED_STEP}$") as raised:
        await _start("report", _FAILED_STEP)
    assert not getattr(raised.value, "__notes__", ())


async def test_a_failed_kill_of_a_holder_that_reported_a_failed_step_is_noted_on_what_it_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kill = holder_start._kill

    async def kill_unproven(process: Any, name: str) -> None:
        await kill(process, name)
        raise SandboxError("the kill was not proven")

    monkeypatch.setattr(holder_start, "_kill", kill_unproven)
    with pytest.raises(SandboxError) as raised:
        await _start("report", _FAILED_STEP)
    assert str(raised.value) == _FAILED_STEP
    assert raised.value.__notes__ == ["the kill was not proven"]


async def test_the_loop_goes_on_while_the_start_of_a_holder_that_does_not_end_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left: list[subprocess.Popen[bytes]] = []
    in_time: list[bool] = []

    async def kill_without_effect(process: subprocess.Popen[bytes], name: str) -> None:
        left.append(process)
        raise SandboxError(f"{name} did not end on its kill")

    monkeypatch.setattr(holder_start, "_kill", kill_without_effect)
    monkeypatch.setattr(holder_start, "HOLDER_READY_SECONDS", 0.2)

    failed = threading.Event()

    def end_the_holder() -> None:
        # At the start's failure, or past it where the start holds the loop, so the test fails on its assertion.
        in_time.append(failed.wait(WAIT_TIMEOUT_S))
        left[0].kill()

    ending = asyncio.get_running_loop().run_in_executor(None, end_the_holder)
    with pytest.raises(SandboxError, match=r"^it did not report within 0\.2 s\n") as raised:
        await start_holder(
            ["sleep", "60"],
            env={"PATH": os.environ["PATH"]},
            holder_pid=lambda pid: pid,
            name="the holder",
            ready_line=READY,
            keep_line=KEEP,
        )
    failed.set()
    await ending
    assert raised.value.__notes__ == ["the holder did not end on its kill"]
    assert in_time == [True], "the loop waited for the holder's end"


async def test_a_holder_whose_pid_cannot_be_read_is_killed_and_named_not_found() -> None:
    spawned: list[int] = []

    def unreadable(pid: int) -> int:
        spawned.append(pid)
        raise FileNotFoundError(f"no record of {pid}")

    with pytest.raises(SandboxError, match=r"^the holder cannot be found: no record of \d+$") as raised:
        await _start("ready", holder_pid=unreadable)
    assert isinstance(raised.value.__cause__, FileNotFoundError)
    assert await process_is_gone(spawned[0])


async def test_a_holder_whose_pid_lookup_fails_otherwise_is_killed_and_raises_that_failure() -> None:
    spawned: list[int] = []

    def broken(pid: int) -> int:
        spawned.append(pid)
        raise ValueError(f"no pid for {pid}")

    with pytest.raises(ValueError, match=r"^no pid for \d+$"):
        await _start("ready", holder_pid=broken)
    assert await process_is_gone(spawned[0])


async def test_a_holder_whose_creator_is_gone_before_it_is_kept_exits() -> None:
    creator, holder = _created("wait")
    try:
        kill_process(creator.pid)
        creator.wait(timeout=WAIT_TIMEOUT_S)
        assert await process_is_gone(holder)
    finally:
        kill_process(holder)
