"""The retry choice: its four levels, the field every record carries it in, a failed attempt's state and the stop."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from tai42_contract.errors import ErrorKind, UnavailableError
from tai42_contract.tools import (
    FailureState,
    RetryLevel,
    ToolRetry,
    caller_stop,
    caller_stopped,
    failure_state,
    failure_state_scope,
    note_failure_state,
    note_retry_in_vain,
    raised_state,
    retry_in_vain,
)


class _Record(BaseModel):
    retry: ToolRetry = RetryLevel.NEVER_REACHED


@pytest.mark.parametrize(
    ("level", "admitted"),
    [
        (RetryLevel.NEVER, set[FailureState]()),
        (RetryLevel.NEVER_REACHED, {FailureState.NEVER_REACHED}),
        (RetryLevel.NOT_KNOWN, {FailureState.NEVER_REACHED, FailureState.NOT_KNOWN}),
        (RetryLevel.RETURNED_FAILURE, set(FailureState)),
    ],
)
def test_each_level_admits_the_states_of_the_levels_before_it(level: RetryLevel, admitted: set[FailureState]) -> None:
    assert {state for state in FailureState if level.admits(state)} == admitted


def test_a_record_without_the_key_reads_the_default() -> None:
    assert _Record.model_validate({}).retry is RetryLevel.NEVER_REACHED


@pytest.mark.parametrize("value", ["never", "never_reached", "not_known", "returned_failure"])
def test_a_record_carries_each_level_through_json(value: str) -> None:
    record = _Record.model_validate_json(f'{{"retry": "{value}"}}')
    assert record.retry is RetryLevel(value)
    assert record.model_dump(mode="json") == {"retry": value}


def test_a_level_outside_the_four_is_refused() -> None:
    with pytest.raises(ValidationError):
        _Record.model_validate({"retry": "always"})


def test_the_field_says_what_each_level_admits() -> None:
    description = _Record.model_json_schema()["properties"]["retry"]["description"]
    assert all(f"`{level.value}`" in description for level in RetryLevel)
    assert "A tool made again may act twice." in description


def test_a_noted_state_is_read_within_its_attempt_and_never_after_it() -> None:
    with failure_state_scope():
        assert failure_state() is None
        note_failure_state(FailureState.NOT_KNOWN)
        assert failure_state() is FailureState.NOT_KNOWN
    assert failure_state() is None
    with failure_state_scope():
        assert failure_state() is None


def test_a_retry_noted_in_vain_is_read_within_its_attempt_alone_and_says_nothing_of_its_state() -> None:
    with failure_state_scope():
        assert retry_in_vain() is False
        note_retry_in_vain()
        with failure_state_scope():
            assert retry_in_vain() is False
        assert (retry_in_vain(), failure_state()) == (True, None)
    assert retry_in_vain() is False


class _TimedOutError(Exception):
    """An error whose own kind says nobody answered in time, of no transport."""

    __tai_error_kind__ = ErrorKind.TIMED_OUT


def _from_a_timeout() -> Exception:
    error = RuntimeError("the work failed")
    error.__cause__ = TimeoutError("no answer")
    return error


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (TimeoutError("no answer"), FailureState.NOT_KNOWN),
        (ConnectionError("dropped"), FailureState.NOT_KNOWN),
        (_TimedOutError("no answer"), FailureState.NOT_KNOWN),
        (UnavailableError("no answer"), FailureState.NOT_KNOWN),
        (_from_a_timeout(), FailureState.RAN),
        (ValueError("no such thing"), FailureState.RAN),
    ],
    ids=["timeout", "connection", "own-timed-out", "own-unavailable", "kind-of-a-cause", "value-error"],
)
def test_a_raise_nobody_noted_is_not_known_where_it_says_itself_that_nobody_answered(
    error: Exception, state: FailureState
) -> None:
    assert raised_state(error) is state


def test_a_nested_attempts_state_is_not_the_outer_ones() -> None:
    with failure_state_scope():
        with failure_state_scope():
            note_failure_state(FailureState.NEVER_REACHED)
        assert failure_state() is None


def test_a_stop_is_asked_when_it_is_read_and_ends_with_its_block() -> None:
    stopped = False
    assert not caller_stopped()
    with caller_stop(lambda: stopped):
        assert not caller_stopped()
        stopped = True
        assert caller_stopped()
    assert not caller_stopped()


def test_a_stop_set_beneath_another_keeps_the_outer_one() -> None:
    with caller_stop(lambda: True), caller_stop(lambda: False):
        assert caller_stopped()
