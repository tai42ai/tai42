"""A holder this worker serves: begun in its own context before ``serve`` returns, and stopped by ``stop_holders``:
told, waited on up to the bound, then its task ended."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import in_virtual_time, park_until

from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, serve, stop_holders

from .conftest import holder_failures

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

_sender = contextvars.ContextVar("sender", default="no sender")


class _RecordingHolder:
    """A holder whose hold records its first step, its stop and its cleanup, or raises before its first await.

    Told to stop, it ends its hold where ``ends_on_stop``, else holds on.
    """

    def __init__(self, session_id: str, failure: BaseException | None = None, *, ends_on_stop: bool = True) -> None:
        self.held = SimpleNamespace(session_id=session_id)
        self.steps: list[Any] = []
        self._failure = failure
        self._ends_on_stop = ends_on_stop
        self._stopped = asyncio.Event()

    def stop(self) -> None:
        self.steps.append("stop")
        if self._ends_on_stop:
            self._stopped.set()

    async def run(self) -> None:
        current = asyncio.current_task()
        assert current is not None
        self.steps.append(("body", _sender.get(), current.get_name()))
        if self._failure is not None:
            raise self._failure
        try:
            await park_until(self._stopped)
        finally:
            self.steps.append("finally")


@pytest.fixture
def stop_bound(monkeypatch: pytest.MonkeyPatch) -> float:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.3")
    reset_all_settings()
    return 0.3


async def test_a_holder_stopped_in_the_step_that_served_it_has_begun_in_its_own_context_and_ends_on_its_word(
    stop_bound: float,
) -> None:
    _sender.set("the request's identity")
    holder = _RecordingHolder("s-served")
    serve(cast("Holder", holder))
    task = _HOLDERS["s-served"][1]
    await stop_holders()
    assert not task.cancelled()
    assert task.exception() is None
    assert holder.steps == [("body", "no sender", "tai-session-holder-s-served"), "stop", "finally"]
    assert "s-served" not in _HOLDERS
    assert _sender.get() == "the request's identity"


@in_virtual_time
async def test_a_holder_still_holding_past_the_bound_has_its_task_ended_and_its_cleanup_run(
    stop_bound: float, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    holder = _RecordingHolder("s-holding", ends_on_stop=False)
    ending = _RecordingHolder("s-ending")
    serve(cast("Holder", holder))
    serve(cast("Holder", ending))
    task, ended = _HOLDERS["s-holding"][1], _HOLDERS["s-ending"][1]
    loop = asyncio.get_running_loop()
    began = loop.time()
    await stop_holders()
    waited = loop.time() - began
    assert waited == pytest.approx(stop_bound)
    assert task.cancelled()
    assert not ended.cancelled()
    assert holder.steps == [("body", "no sender", "tai-session-holder-s-holding"), "stop", "finally"]
    assert [record.getMessage() for record in caplog.records] == [
        "session s-holding: its holder still held past TAI_SESSIONS_STOP_SECONDS (0.3); its task is ended"
    ]
    assert _HOLDERS == {}


async def test_a_holder_served_while_the_stop_runs_is_told_as_it_starts(stop_bound: float) -> None:
    first = _RecordingHolder("s-first", ends_on_stop=False)
    late = _RecordingHolder("s-late", ends_on_stop=False)
    serve(cast("Holder", first))

    def stop_and_serve_another() -> None:
        first.steps.append("stop")
        serve(cast("Holder", late))

    first.stop = stop_and_serve_another  # type: ignore[method-assign]
    await stop_holders()
    assert late.steps == ["stop", ("body", "no sender", "tai-session-holder-s-late"), "finally"]
    assert _HOLDERS == {}
    after = _RecordingHolder("s-after", ends_on_stop=False)
    serve(cast("Holder", after))
    assert after.steps == [("body", "no sender", "tai-session-holder-s-after")]
    left = _HOLDERS["s-after"][1]
    left.cancel()
    await asyncio.gather(left, return_exceptions=True)


@in_virtual_time
async def test_a_stop_with_no_holder_returns_at_once(stop_bound: float) -> None:
    loop = asyncio.get_running_loop()
    began = loop.time()
    await stop_holders()
    assert loop.time() - began == 0


async def test_a_holder_that_raises_before_its_first_await_is_its_task_s_failure_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    failure = RuntimeError("the hold failed at its start")
    holder = _RecordingHolder("s-raising", failure)
    serve(cast("Holder", holder))
    assert held_here("s-raising") is None
    await asyncio.sleep(0)
    assert holder_failures(caplog, "s-raising") == [failure]
    assert "s-raising" not in _HOLDERS
