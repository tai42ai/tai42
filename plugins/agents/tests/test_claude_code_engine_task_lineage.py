"""Whose a task's messages are: the task each is of, and the tasks a refused turn started."""

from __future__ import annotations

import pytest
from claude_agent_sdk import TaskStartedMessage

from tai42_agents.claude_code.engine.task_lineage import TaskLineage

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous
from ._claude_sdk_fake import messages_of


async def _read_start(lineage: TaskLineage, frame: frames.Frame) -> TaskStartedMessage:
    (message,) = await messages_of(frame)
    assert isinstance(message, TaskStartedMessage)
    lineage.read_start(message)
    return message


@pytest.mark.parametrize("parent", [None, "a"])
@asynchronous
async def test_a_start_is_of_the_task_whose_agent_made_it(parent: str | None) -> None:
    lineage = TaskLineage()
    start = await _read_start(lineage, frames.task_started("k", run_id="r", tool_use_id="t", parent_task_id=parent))
    assert lineage.task_of(start) == parent


@asynchronous
async def test_a_tasks_message_and_its_agents_are_of_that_task() -> None:
    lineage = TaskLineage()
    await _read_start(lineage, frames.task_started("k", run_id="r", tool_use_id="t"))
    messages = await messages_of(
        frames.task_updated("k", run_id="r", patch={}),
        frames.task_notification("k", run_id="r", tool_use_id="t"),
        frames.text_delta("a", parent_tool_use_id="t"),
        frames.tool_result("c", "ok", parent_tool_use_id="t"),
    )
    assert [lineage.task_of(message) for message in messages] == ["k"] * 4


@asynchronous
async def test_a_message_of_the_turns_own_or_of_a_tool_use_not_read_is_of_no_task() -> None:
    lineage = TaskLineage()
    messages = await messages_of(
        frames.text_delta("a"), frames.text_delta("a", parent_tool_use_id="unread"), frames.result()
    )
    assert [lineage.task_of(message) for message in messages] == [None] * 3


@asynchronous
async def test_a_refused_task_is_refused_until_it_is_admitted_though_its_next_start_is_read() -> None:
    lineage = TaskLineage()
    start = frames.task_started("k", run_id="r", tool_use_id="t")
    await _read_start(lineage, start)
    assert not lineage.is_refused("k")
    lineage.refuse("k")
    assert lineage.is_refused("k")
    assert not lineage.is_refused("another")
    assert not lineage.is_refused(None)
    await _read_start(lineage, start)
    assert lineage.is_refused("k")
    lineage.admit("k")
    assert not lineage.is_refused("k")


@asynchronous
async def test_a_task_is_undecided_until_each_of_its_starts_is_refused_or_admitted() -> None:
    lineage = TaskLineage()
    assert not lineage.is_undecided("k")
    for run_id in ("r1", "r2"):
        await _read_start(lineage, frames.task_started("k", run_id=run_id, tool_use_id="t"))
    assert lineage.is_undecided("k")
    assert not lineage.is_undecided("another")
    lineage.refuse("k")
    assert lineage.is_undecided("k")
    lineage.admit("k")
    assert not lineage.is_undecided("k")
