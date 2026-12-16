"""The scripted kind's own tasks: what a task's raise becomes, with the hold standing and once it ended."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import cast

import pytest
from tai42_contract.agent_kinds import HoldEnded, SessionRuntime

from tai42_e2e_kinds.engine import ENGINE_TASK_FAILED_CODE, _failing_the_session

pytestmark = pytest.mark.needs("no-stack")


class _Runtime:
    """A runtime whose ``fail`` records its call, or raises ``HoldEnded`` once the hold has ended."""

    def __init__(self, *, hold_ended: bool) -> None:
        self.session = SimpleNamespace(id="session-1")
        self.hold_ended = hold_ended
        self.failures: list[tuple[str, str]] = []

    async def fail(self, code: str, message: str) -> None:
        if self.hold_ended:
            raise HoldEnded("hold ended")
        self.failures.append((code, message))


async def _breaks() -> None:
    raise RuntimeError("the engine's own task broke")


async def test_a_task_that_raises_fails_the_session_with_what_it_raised() -> None:
    runtime = _Runtime(hold_ended=False)
    await _failing_the_session(cast(SessionRuntime, runtime), _breaks())
    assert runtime.failures == [(ENGINE_TASK_FAILED_CODE, "the engine's own task broke")]


async def test_a_task_that_raises_once_the_hold_ended_logs_what_it_raised(caplog: pytest.LogCaptureFixture) -> None:
    runtime = _Runtime(hold_ended=True)
    with caplog.at_level(logging.ERROR, logger="tai42_e2e_kinds.engine"):
        await _failing_the_session(cast(SessionRuntime, runtime), _breaks())
    [record] = [record for record in caplog.records if record.name == "tai42_e2e_kinds.engine"]
    assert record.levelno == logging.ERROR
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "the engine's own task broke"
