"""The scripted kind's own tasks: a task's raise fails the session, and a failure that cannot is logged at its end."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import cast

import pytest
from tai42_contract.agent_kinds import HoldEnded, RuntimeRefused, SessionRuntime

from tai42_e2e_kinds.engine import ENGINE_TASK_FAILED_CODE, ScriptedKind

pytestmark = pytest.mark.needs("no-stack")

_LOGGER = "tai42_e2e_kinds.engine"


class _Runtime:
    """A runtime whose ``fail`` records its call, or raises ``fail_error`` where one is given."""

    def __init__(self, fail_error: Exception | None = None) -> None:
        self.session = SimpleNamespace(id="session-1")
        self.fail_error = fail_error
        self.failures: list[tuple[str, str]] = []

    async def fail(self, code: str, message: str) -> None:
        if self.fail_error is not None:
            raise self.fail_error
        self.failures.append((code, message))


async def _breaks() -> None:
    raise RuntimeError("the engine's own task broke")


async def _run_spawned(kind: ScriptedKind, runtime: _Runtime) -> None:
    """Spawn ``_breaks`` as the kind's own task and return once it ended; its done callback runs before ``wait``'s."""
    kind._spawn(cast(SessionRuntime, runtime), _breaks())
    [task] = kind._tasks
    await asyncio.wait([task])


async def test_a_task_that_raises_fails_the_session_with_what_it_raised(caplog: pytest.LogCaptureFixture) -> None:
    kind = ScriptedKind("scripted", credential_settings=[])
    runtime = _Runtime()
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        await _run_spawned(kind, runtime)
    assert runtime.failures == [(ENGINE_TASK_FAILED_CODE, "the engine's own task broke")]
    assert [record for record in caplog.records if record.name == _LOGGER] == []
    assert kind._tasks == set()


@pytest.mark.parametrize(
    "fail_error",
    [HoldEnded("hold ended"), RuntimeRefused("refused"), OSError("the write failed")],
    ids=["hold-ended", "runtime-refused", "write-error"],
)
async def test_a_failure_the_session_cannot_take_is_logged_with_what_the_work_raised(
    fail_error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    kind = ScriptedKind("scripted", credential_settings=[])
    runtime = _Runtime(fail_error)
    with caplog.at_level(logging.ERROR, logger=_LOGGER):
        await _run_spawned(kind, runtime)
    [record] = [record for record in caplog.records if record.name == _LOGGER]
    assert record.levelno == logging.ERROR
    assert "session-1" in record.getMessage()
    assert record.exc_info is not None
    logged = record.exc_info[1]
    assert logged is not None
    assert logged is fail_error
    assert isinstance(logged.__context__, RuntimeError)
    assert str(logged.__context__) == "the engine's own task broke"
    assert runtime.failures == []
    assert kind._tasks == set()
