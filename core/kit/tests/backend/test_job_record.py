"""A job's kwargs as a record shows them: the placeholder for each argument the job's tool marks a secret."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from typing import Any

import pytest
from fastmcp.tools import Tool
from tai42_contract.app import tai42_app
from tai42_contract.backend.scheduling import SCHEDULE_NAME_KEY
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretText

from tai42_kit.backend.job_record import recorded_job_kwargs
from tai42_kit.utils.schedule_subject import (
    FOLLOW_UP_ARG,
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_DOOR_ARG,
    SCHEDULE_TARGET_KIND_ARG,
    WAITING_RUN_ARG,
)

_TOOL_NAME_ARG = "backend_tool_name"


def store(name: str, value: SecretText, env: dict[str, SecretText] | None = None) -> None:
    """A tool that takes secrets."""


def note(name: str, value: str) -> None:
    """A tool that takes none."""


class _Tools:
    def __init__(self) -> None:
        self._held = {func.__name__: Tool.from_function(func) for func in (store, note)}

    async def has_tool(self, key: str) -> bool:
        return key in self._held

    async def get_tool(self, key: str) -> Tool:
        return self._held[key]


class _App:
    def __init__(self) -> None:
        self.tools = _Tools()


@pytest.fixture(autouse=True)
def _bound_app() -> Iterator[None]:
    with tai42_app.bound(_App()):
        yield


async def test_a_marked_argument_reads_the_placeholder_and_the_others_as_given():
    kwargs = {_TOOL_NAME_ARG: "store", "name": "a", "value": "s3cr3t", "env": {"KEY": "s3cr3t"}}

    recorded = await recorded_job_kwargs(kwargs, _TOOL_NAME_ARG)

    assert recorded == {
        _TOOL_NAME_ARG: "store",
        "name": "a",
        "value": SECRET_PLACEHOLDER,
        "env": {"KEY": SECRET_PLACEHOLDER},
    }
    assert list(recorded) == list(kwargs)


async def test_the_job_keeps_its_own_kwargs():
    kwargs = {_TOOL_NAME_ARG: "store", "name": "a", "value": "s3cr3t", "env": {"KEY": "s3cr3t"}}
    given = deepcopy(kwargs)

    await recorded_job_kwargs(kwargs, _TOOL_NAME_ARG)

    assert kwargs == given


async def test_what_the_platform_stamps_on_a_job_reads_as_given():
    stamps: dict[str, Any] = {
        SCHEDULE_DOOR_ARG: "nightly",
        SCHEDULE_TARGET_KIND_ARG: "tool",
        FORWARDED_STATE_CONTEXT_ARG: {"door": "chat"},
        FOLLOW_UP_ARG: {"tool": "backend_follow_up", "context": {"queue": None}},
    }

    recorded = await recorded_job_kwargs({_TOOL_NAME_ARG: "store", "value": "s3cr3t", **stamps}, _TOOL_NAME_ARG)

    assert recorded == {_TOOL_NAME_ARG: "store", "value": SECRET_PLACEHOLDER, **stamps}


@pytest.mark.parametrize("tool", ["store", "note", "elsewhere"])
async def test_the_run_that_waits_for_the_job_reads_the_placeholder(tool: str):
    waiting = {"door": {"deferred_binding": {"run_input": {"value": "s3cr3t"}}}}

    recorded = await recorded_job_kwargs({_TOOL_NAME_ARG: tool, WAITING_RUN_ARG: waiting}, _TOOL_NAME_ARG)

    assert recorded == {_TOOL_NAME_ARG: tool, WAITING_RUN_ARG: SECRET_PLACEHOLDER}


async def test_an_argument_the_tool_does_not_declare_reads_the_placeholder():
    kwargs = {_TOOL_NAME_ARG: "store", "vale": "s3cr3t", SCHEDULE_NAME_KEY: "s3cr3t"}

    recorded = await recorded_job_kwargs(kwargs, _TOOL_NAME_ARG)

    assert recorded == {_TOOL_NAME_ARG: "store", "vale": SECRET_PLACEHOLDER, SCHEDULE_NAME_KEY: SECRET_PLACEHOLDER}


@pytest.mark.parametrize(
    "kwargs",
    [
        {_TOOL_NAME_ARG: "note", "name": "a", "value": "plain"},
        {},
    ],
    ids=["a tool that marks none", "no kwargs"],
)
async def test_kwargs_no_tool_marks_read_as_given(kwargs: dict[str, Any]):
    assert await recorded_job_kwargs(kwargs, _TOOL_NAME_ARG) == kwargs


@pytest.mark.parametrize(
    "named", [{_TOOL_NAME_ARG: "elsewhere"}, {}], ids=["a name of no tool", "a job that names no tool"]
)
async def test_every_argument_of_a_tool_the_app_does_not_hold_reads_the_placeholder(named: dict[str, Any]):
    stamps: dict[str, Any] = {SCHEDULE_DOOR_ARG: "nightly", SCHEDULE_TARGET_KIND_ARG: "tool"}
    kwargs = {"name": "a", "env": {"KEY": "s3cr3t"}, "limit": None, **stamps, **named}
    given = deepcopy(kwargs)

    recorded = await recorded_job_kwargs(kwargs, _TOOL_NAME_ARG)

    hidden = dict.fromkeys(("name", "env", "limit"), SECRET_PLACEHOLDER)
    assert recorded == {**hidden, **stamps, **named}
    assert list(recorded) == list(kwargs)
    assert kwargs == given
