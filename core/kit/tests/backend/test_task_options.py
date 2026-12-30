"""The branch tools' task options and the split taking them out of a dispatch's kwargs."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.backend import SCHEDULE_CADENCE_KEY, SCHEDULE_NAME_KEY

from tai42_kit.backend import (
    BACKEND_TASK_OPTS,
    CALLBACK_OPTION,
    FOLLOW_UP_TOOL,
    SCHEDULE_OPTS,
    CallbackSchema,
    read_task_timing,
    split_task_options,
    take_callback,
)
from tai42_kit.utils.schedule_subject import FOLLOW_UP_ARG, FORWARDED_STATE_CONTEXT_ARG


def test_every_backend_honours_the_same_task_options() -> None:
    assert set(BACKEND_TASK_OPTS) == {"countdown", "expires", "eta", CALLBACK_OPTION, "queue"}
    assert BACKEND_TASK_OPTS[CALLBACK_OPTION] == CallbackSchema | None


def test_the_schedule_options_are_the_name_and_the_cadence() -> None:
    assert set(SCHEDULE_OPTS) == {SCHEDULE_NAME_KEY, SCHEDULE_CADENCE_KEY}


def test_split_takes_the_options_out_and_keeps_only_given_values() -> None:
    kwargs: dict[str, Any] = {"x": 1, "countdown": 0, "eta": None, "queue": "gpu"}
    options = split_task_options(kwargs, BACKEND_TASK_OPTS)
    assert options == {"countdown": 0, "queue": "gpu"}
    assert kwargs == {"x": 1}


def test_split_leaves_kwargs_alone_when_no_option_rode_along() -> None:
    kwargs: dict[str, Any] = {"x": 1}
    assert split_task_options(kwargs, BACKEND_TASK_OPTS) == {}
    assert kwargs == {"x": 1}


def test_take_callback_pops_it_and_carries_the_forwarded_context() -> None:
    callback = CallbackSchema(tool="follow_up")
    options: dict[str, Any] = {CALLBACK_OPTION: callback, "countdown": 5}
    taken = take_callback(options, {"x": 1, FORWARDED_STATE_CONTEXT_ARG: {"door": "api"}})
    assert taken is callback
    assert options == {"countdown": 5}
    assert callback.carried_kwargs[FORWARDED_STATE_CONTEXT_ARG] == {"door": "api"}


@pytest.mark.parametrize("queue", [None, "gpu"])
def test_take_callback_stamps_what_follows_the_run_where_it_pauses(queue: str | None) -> None:
    options: dict[str, Any] = {CALLBACK_OPTION: {"tool": "next"}, **({"queue": queue} if queue else {})}
    kwargs: dict[str, Any] = {"x": 1, FORWARDED_STATE_CONTEXT_ARG: {"door": "api"}}
    taken = take_callback(options, kwargs)
    assert taken is not None
    assert kwargs[FOLLOW_UP_ARG]["tool"] == FOLLOW_UP_TOOL
    assert kwargs[FOLLOW_UP_ARG]["context"] == {"callback": taken.model_dump(mode="json"), "queue": queue}


def test_take_callback_validates_a_mapping_into_the_schema() -> None:
    taken = take_callback({CALLBACK_OPTION: {"tool": "follow_up"}}, {})
    assert isinstance(taken, CallbackSchema)
    assert taken.tool == "follow_up"


def test_take_callback_is_none_without_one() -> None:
    options: dict[str, Any] = {"countdown": 5}
    kwargs: dict[str, Any] = {}
    assert take_callback(options, kwargs) is None
    assert kwargs == {}
    assert options == {"countdown": 5}


def test_read_task_timing_reads_seconds_given_as_text_or_number() -> None:
    timed = read_task_timing({"countdown": 5, "expires": "90", "queue": "gpu"})
    assert timed == {"countdown": 5.0, "expires": 90.0, "queue": "gpu"}
    assert isinstance(timed["countdown"], float)
    assert isinstance(timed["expires"], float)


def test_read_task_timing_reads_eta_as_an_aware_datetime() -> None:
    timed = read_task_timing({"eta": "2030-01-02T03:04:05+02:00"})
    assert timed == {"eta": datetime(2030, 1, 2, 1, 4, 5, tzinfo=UTC)}


def test_read_task_timing_reads_an_eta_without_an_offset_as_utc() -> None:
    timed = read_task_timing({"eta": "2030-01-02T03:04:05"})
    assert timed["eta"] == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert timed["eta"].tzinfo is not None


def test_read_task_timing_lets_eta_win_over_countdown() -> None:
    timed = read_task_timing({"eta": "2030-01-02T03:04:05+00:00", "countdown": 30})
    assert timed == {"eta": datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)}


def test_read_task_timing_leaves_the_given_options_alone() -> None:
    options: dict[str, Any] = {"expires": "90"}
    read_task_timing(options)
    assert options == {"expires": "90"}


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"expires": "soon"}, "task option 'expires' must be a number of seconds, got 'soon'"),
        ({"countdown": "later"}, "task option 'countdown' must be a number of seconds, got 'later'"),
        ({"eta": "tomorrow"}, "task option 'eta' must be an ISO-format datetime, got 'tomorrow'"),
    ],
)
def test_read_task_timing_raises_on_a_value_that_does_not_read(options: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
        read_task_timing(options)
