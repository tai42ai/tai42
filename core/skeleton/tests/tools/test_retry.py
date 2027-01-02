"""The attempts of one tool call: what is known of a failed one, and after which a level makes the call once more."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import pytest
from fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.conversations import TurnSupersededError
from tai42_contract.errors import ErrorKind, UnavailableError
from tai42_contract.interactions.continuation import ParkRunTakenDownError
from tai42_contract.monitoring import MonitoringLevel, SpanKind
from tai42_contract.retry import (
    FailureState,
    RetryLevel,
    caller_stop,
    failure_state,
    failure_state_scope,
    note_failure_state,
    note_retry_in_vain,
)
from tai42_kit.utils.run_bound import bounded_run

from tai42_skeleton.tools.binding.in_process_run import in_process_body
from tai42_skeleton.tools.retry import dispatch_with_retry
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.function_tool import function_tool_running
from .._fakes.recording_monitoring import RecordingMonitoring
from .._textless_errors import textless_errors

_EVERY_LEVEL = pytest.mark.parametrize("level", list(RetryLevel), ids=str)

_FAILED = CallToolResult(content=[TextContent(type="text", text="the service refused")], isError=True)


class _TimedOutError(Exception):
    """An error whose own kind says nobody answered in time, of no transport."""

    __tai_error_kind__ = ErrorKind.TIMED_OUT


class _CancelledCallError(Exception):
    """An error that says the call was cancelled."""

    __tai_error_kind__ = ErrorKind.CANCELLED


class _OwedError(Exception):
    """An error that says the act landed and its completion is owed."""

    __tai_error_kind__ = ErrorKind.COMPLETION_OWED


class _Call:
    """An attempt that fails as ``fail`` says its first ``times`` times, then answers ``ok``."""

    def __init__(self, fail: Callable[[], Any], times: int = 99) -> None:
        self._fail = fail
        self._times = times
        self.made = 0
        self.outcomes: list[dict[str, Any]] = []

    async def _attempt(self) -> Any:
        self.made += 1
        return self._fail() if self.made <= self._times else "ok"

    async def at(self, level: RetryLevel) -> Any:
        """Dispatch the call at ``level``, each attempt's outcome kept."""
        return await dispatch_with_retry("probe", level, self._attempt, on_attempt=self.outcomes.append)


def _raising(error: BaseException, state: FailureState | None = None) -> Callable[[], Any]:
    """A failure that raises ``error``, ``state`` noted by its owner first where one is given."""

    def fail() -> Any:
        if state is not None:
            note_failure_state(state)
        raise error

    return fail


def _raising_from(error: Exception, cause: Exception) -> Callable[[], Any]:
    def fail() -> Any:
        raise error from cause

    return fail


def _returning(result: Any, state: FailureState | None = None) -> Callable[[], Any]:
    def fail() -> Any:
        if state is not None:
            note_failure_state(state)
        return result

    return fail


# -- which failures each level makes the call again after ------------------------------------------


@pytest.mark.parametrize(
    ("state", "levels"),
    [
        (FailureState.NEVER_REACHED, [RetryLevel.NEVER_REACHED, RetryLevel.NOT_KNOWN, RetryLevel.RETURNED_FAILURE]),
        (FailureState.NOT_KNOWN, [RetryLevel.NOT_KNOWN, RetryLevel.RETURNED_FAILURE]),
        (FailureState.RAN, [RetryLevel.RETURNED_FAILURE]),
    ],
    ids=str,
)
@pytest.mark.parametrize("raised", [True, False], ids=["raised", "returned"])
@_EVERY_LEVEL
async def test_a_call_is_made_once_more_exactly_where_its_level_admits_what_is_known_of_the_failure(
    level: RetryLevel, raised: bool, state: FailureState, levels: list[RetryLevel]
) -> None:
    call = _Call(_raising(RuntimeError("it broke"), state) if raised else _returning(_FAILED, state), times=1)
    if level in levels:
        assert await call.at(level) == "ok"
        assert call.outcomes == [
            {"attempt": 1, "outcome": "error", "error_kind": "unknown", "state": state.value, "retried": True},
            {"attempt": 2, "outcome": "success"},
        ]
        return
    if raised:
        with pytest.raises(RuntimeError, match="it broke"):
            await call.at(level)
    else:
        assert await call.at(level) is _FAILED
    assert call.outcomes == [
        {"attempt": 1, "outcome": "error", "error_kind": "unknown", "state": state.value, "retried": False}
    ]


@pytest.mark.parametrize(
    ("fail", "kind", "state"),
    [
        (_raising(TimeoutError("no answer")), "timed_out", "not_known"),
        (_raising(ConnectionError("dropped")), "unavailable", "not_known"),
        (_raising(_TimedOutError("no answer")), "timed_out", "not_known"),
        (_raising(UnavailableError("no answer")), "unavailable", "not_known"),
        (_raising_from(RuntimeError("the work failed"), TimeoutError("no answer")), "timed_out", "ran"),
        (_raising(ValueError("no such thing")), "bad_input", "ran"),
        (_returning(_FAILED), "unknown", "ran"),
    ],
    ids=["timeout", "connection", "own-timed-out", "own-unavailable", "kind-of-a-cause", "value-error", "returned"],
)
async def test_what_is_known_of_a_failure_nobody_noted_is_read_of_the_failure(
    fail: Callable[[], Any], kind: str, state: str
) -> None:
    call = _Call(fail, times=1)
    assert await call.at(RetryLevel.RETURNED_FAILURE) == "ok"
    assert [(first["error_kind"], first["state"]) for first in call.outcomes[:1]] == [(kind, state)]


@pytest.mark.parametrize(
    ("level", "attempts"),
    [
        (RetryLevel.NEVER, 1),
        (RetryLevel.NEVER_REACHED, 1),
        (RetryLevel.NOT_KNOWN, 1),
        (RetryLevel.RETURNED_FAILURE, 2),
    ],
    ids=str,
)
async def test_arguments_a_signature_refuses_are_tried_again_only_where_a_returned_failure_is(
    level: RetryLevel, attempts: int
) -> None:
    async def probe(x: int) -> None: ...

    body = in_process_body("probe", function_tool_running(probe), FastMCP("test"))
    outcomes: list[dict[str, Any]] = []
    with pytest.raises(ToolArgumentsRefusedError):
        await dispatch_with_retry("probe", level, lambda: body({"x": "one"}), on_attempt=outcomes.append)
    assert [outcome["state"] for outcome in outcomes] == ["ran"] * attempts


async def test_the_second_attempt_s_outcome_is_the_call_s() -> None:
    failures: list[Exception] = [ConnectionError("first"), ConnectionError("second"), ConnectionError("third")]

    async def attempt() -> Any:
        raise failures.pop(0)

    with pytest.raises(ConnectionError, match="second"):
        await dispatch_with_retry("probe", RetryLevel.NOT_KNOWN, attempt)
    assert len(failures) == 1


async def test_a_second_attempt_s_returned_failure_is_answered_and_recorded_as_the_failure_it_is() -> None:
    call = _Call(_returning(_FAILED))
    assert await call.at(RetryLevel.RETURNED_FAILURE) is _FAILED
    assert [(outcome["outcome"], outcome["retried"]) for outcome in call.outcomes] == [
        ("error", True),
        ("error", False),
    ]


async def test_what_an_attempt_noted_is_not_read_of_the_next() -> None:
    fails = iter([_raising(RuntimeError("first"), FailureState.NEVER_REACHED), _raising(RuntimeError("second"))])
    call = _Call(lambda: next(fails)())
    with failure_state_scope():
        with pytest.raises(RuntimeError, match="second"):
            await call.at(RetryLevel.NEVER_REACHED)
        assert failure_state() is None
    assert [outcome["state"] for outcome in call.outcomes] == ["never_reached", "ran"]


async def test_a_nested_call_s_failure_handed_on_ran_for_the_call_around_it() -> None:
    nested = _Call(_returning(_FAILED, FailureState.NEVER_REACHED))

    async def attempt() -> Any:
        return await nested.at(RetryLevel.NEVER)

    outcomes: list[dict[str, Any]] = []
    assert await dispatch_with_retry("outer", RetryLevel.NOT_KNOWN, attempt, on_attempt=outcomes.append) is _FAILED
    assert (nested.outcomes[0]["state"], [outcome["state"] for outcome in outcomes]) == ("never_reached", ["ran"])


# -- what no level makes a call again after --------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [_CancelledCallError("cancelled"), _OwedError("it landed"), ParkRunTakenDownError("the run is gone")],
    ids=["cancelled", "completion-owed", "run-taken-down"],
)
@_EVERY_LEVEL
async def test_a_failure_that_no_second_attempt_mends_is_the_call_s_at_every_level(
    level: RetryLevel, error: Exception
) -> None:
    call = _Call(_raising(error, FailureState.NEVER_REACHED))
    with pytest.raises(type(error)):
        await call.at(level)
    assert (call.made, call.outcomes[0]["retried"]) == (1, False)


@pytest.mark.parametrize("returned", [False, True], ids=["raised", "returned"])
@_EVERY_LEVEL
async def test_a_call_whose_second_attempt_was_noted_to_gain_nothing_is_made_once(
    level: RetryLevel, returned: bool
) -> None:
    fail = _returning(_FAILED) if returned else _raising(RuntimeError("it broke"))

    def noted() -> Any:
        note_failure_state(FailureState.NEVER_REACHED)
        note_retry_in_vain()
        return fail()

    call = _Call(noted)
    with contextlib.nullcontext() if returned else pytest.raises(RuntimeError, match="it broke"):
        assert await call.at(level) is _FAILED
    assert call.made == 1
    assert (call.outcomes[0]["state"], call.outcomes[0]["retried"]) == ("never_reached", False)


async def test_a_retry_a_nested_call_noted_in_vain_is_not_the_outer_call_s() -> None:
    def noted() -> Any:
        note_retry_in_vain()
        raise RuntimeError("it broke")

    nested = _Call(noted)

    async def attempt() -> Any:
        return await nested.at(RetryLevel.NEVER)

    with pytest.raises(RuntimeError, match="it broke"):
        await dispatch_with_retry("outer", RetryLevel.RETURNED_FAILURE, attempt)
    assert nested.made == 2


@pytest.mark.parametrize("error", [asyncio.CancelledError(), TurnSupersededError("newer-1")], ids=["cancel", "turn"])
async def test_what_is_no_failure_of_the_tool_propagates_at_once_with_no_outcome(error: BaseException) -> None:
    call = _Call(_raising(error, FailureState.NEVER_REACHED))
    with pytest.raises(type(error)):
        await call.at(RetryLevel.RETURNED_FAILURE)
    assert (call.made, call.outcomes) == (1, [])


@pytest.mark.parametrize("nested", [False, True], ids=["own", "above-a-nested-call"])
@_EVERY_LEVEL
async def test_a_call_whose_caller_was_stopped_is_not_made_again(level: RetryLevel, nested: bool) -> None:
    stopped: list[bool] = []

    def fail() -> Any:
        stopped.append(True)
        note_failure_state(FailureState.NEVER_REACHED)
        raise RuntimeError("it broke")

    call = _Call(fail)

    async def within() -> Any:
        return await call.at(level)

    with caller_stop(lambda: bool(stopped)), pytest.raises(RuntimeError, match="it broke"):
        await (dispatch_with_retry("outer", level, within) if nested else within())
    assert call.made == 1


async def test_a_call_whose_run_s_time_is_spent_is_not_made_again() -> None:
    made: list[int] = []

    async def attempt() -> Any:
        made.append(1)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise ConnectionError("the service went away") from None

    async def run() -> None:
        async with bounded_run(0.02):
            await dispatch_with_retry("probe", RetryLevel.RETURNED_FAILURE, attempt)

    with pytest.raises(ConnectionError):
        await run()
    assert made == [1]


# -- the second attempt's span ---------------------------------------------------------------------------


def _spans(monitoring: RecordingMonitoring) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Each span's metadata and what its attempt's failure marked it with."""
    marked = ("level", "status_message", "metadata")
    return [
        (recorded["metadata"], [{key: update[key] for key in marked} for update in recorded["span"].updates])
        for recorded in monitoring.writer.spans
    ]


async def test_a_second_attempt_is_one_span_that_says_what_was_known_of_the_first_failure(recording_monitoring) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    call = _Call(_raising(ConnectionError("dropped"), FailureState.NEVER_REACHED), times=1)
    assert await call.at(RetryLevel.NEVER_REACHED) == "ok"

    [span] = recording_monitoring.writer.spans
    assert (span["name"], span["kind"]) == ("tool-attempt:probe", SpanKind.TOOL)
    assert _spans(recording_monitoring) == [
        ({"retry.attempt": 2, "error_kind": "unavailable", "state": "never_reached"}, [])
    ]


@pytest.mark.parametrize(
    ("fail", "text", "detail"),
    [
        (
            _raising(ChannelDeliveryError("503", retryable=True)),
            "503",
            {"error.type": "ChannelDeliveryError", "error.kind": "delivery_failed"},
        ),
        (_returning(_FAILED), "the service refused", {"error.kind": "unknown"}),
    ],
    ids=["raised", "returned"],
)
async def test_a_second_attempt_that_fails_marks_its_span_with_its_own_failure(
    fail: Callable[[], Any], text: str, detail: dict[str, Any], recording_monitoring
) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    fails = iter([_raising(ConnectionError("dropped")), fail])
    call = _Call(lambda: next(fails)())
    with contextlib.suppress(ChannelDeliveryError):
        assert await call.at(RetryLevel.NOT_KNOWN) is _FAILED
    [(_, marked)] = _spans(recording_monitoring)
    assert marked == [
        {"level": MonitoringLevel.ERROR, "status_message": text, "metadata": {**detail, "retryable": False}}
    ]


@pytest.mark.parametrize("times", [0, 99], ids=["answers", "fails"])
@_EVERY_LEVEL
async def test_a_call_made_once_opens_no_span(level: RetryLevel, times: int, recording_monitoring) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    call = _Call(_raising(_CancelledCallError("cancelled")), times=times)
    with contextlib.suppress(_CancelledCallError):
        await call.at(level)
    assert (call.made, recording_monitoring.writer.spans) == (1, [])


async def test_a_second_attempt_with_no_trace_opens_no_span(recording_monitoring) -> None:
    recording_monitoring.writer.active_trace_id = None
    assert await _Call(_raising(ConnectionError("dropped")), times=1).at(RetryLevel.NOT_KNOWN) == "ok"
    assert recording_monitoring.writer.spans == []


@textless_errors
async def test_an_error_that_gives_no_text_reaches_its_caller_past_its_second_attempt_s_span(
    recording_monitoring, error: Exception
) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    with pytest.raises(type(error)):
        await _Call(_raising(error)).at(RetryLevel.RETURNED_FAILURE)
    [(_, [marked])] = _spans(recording_monitoring)
    assert (marked["level"], marked["status_message"]) == (MonitoringLevel.ERROR, type(error).__name__)
