"""The kit's holder start: a holder kept outlives its creator; one that reports a failed step raises it; one whose
creator is gone before it is kept is left nowhere."""

from __future__ import annotations

import os
import subprocess
import sys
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


async def _start_reporting(line: str) -> None:
    await start_holder(
        [sys.executable, str(HOLDER_PROGRAM), "report", line],
        env={},
        holder_pid=lambda pid: pid,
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
        await _start_reporting(_FAILED_STEP)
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
        await _start_reporting(_FAILED_STEP)
    assert str(raised.value) == _FAILED_STEP
    assert raised.value.__notes__ == ["the kill was not proven"]


async def test_a_holder_whose_creator_is_gone_before_it_is_kept_exits() -> None:
    creator, holder = _created("wait")
    try:
        kill_process(creator.pid)
        creator.wait(timeout=WAIT_TIMEOUT_S)
        assert await process_is_gone(holder)
    finally:
        kill_process(holder)
