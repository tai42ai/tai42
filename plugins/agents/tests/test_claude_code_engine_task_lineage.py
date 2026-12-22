"""Which run of a task each message is of, and which runs a refused turn started."""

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


async def _read_calls(lineage: TaskLineage, *played: frames.Frame) -> None:
    for message in await messages_of(*played):
        lineage.read_calls(message)


@asynchronous
async def test_a_start_is_of_the_run_whose_message_made_its_call_whatever_its_launcher() -> None:
    lineage = TaskLineage()
    await _read_calls(lineage, frames.agent_call("ta"))
    await _read_start(lineage, frames.task_started("a", run_id="r", tool_use_id="ta"))
    await _read_calls(lineage, frames.agent_call("tk", by="ta"), frames.agent_call("send", name="SendMessage"))
    by_a = await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="tk", parent_task_id="a"))
    by_main = await _read_start(lineage, frames.task_started("k", run_id="r2", tool_use_id="send", parent_task_id="a"))
    assert (lineage.run_of(by_a), lineage.run_of(by_main)) == ("r", None)


@asynchronous
async def test_a_start_keeps_its_run_once_its_call_is_answered() -> None:
    lineage = TaskLineage()
    await _read_calls(lineage, frames.agent_call("ta"))
    await _read_start(lineage, frames.task_started("a", run_id="r", tool_use_id="ta"))
    await _read_calls(lineage, frames.agent_call("tk", by="ta"))
    start = await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="tk"))
    await _read_calls(lineage, frames.tool_result("tk", "launched", parent_tool_use_id="ta"))
    assert lineage.run_of(start) == "r"


@asynchronous
async def test_a_start_of_no_call_read_or_of_an_answered_one_is_of_no_run() -> None:
    lineage = TaskLineage()
    await _read_calls(lineage, frames.agent_call("ta"))
    await _read_start(lineage, frames.task_started("a", run_id="r", tool_use_id="ta"))
    await _read_calls(
        lineage, frames.agent_call("tk", by="ta"), frames.tool_result("tk", "ok", parent_tool_use_id="ta")
    )
    answered = await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="tk", parent_task_id="a"))
    unread = await _read_start(lineage, frames.task_started("n", run_id="r2", tool_use_id="never", parent_task_id="a"))
    callless = await _read_start(
        lineage, frames.task_started("m", run_id="r3", tool_use_id="t") | {"tool_use_id": None}
    )
    assert [lineage.run_of(start) for start in (answered, unread, callless)] == [None, None, None]


@asynchronous
async def test_a_runs_message_and_its_agents_are_of_that_run() -> None:
    lineage = TaskLineage()
    await _read_start(lineage, frames.task_started("k", run_id="r", tool_use_id="t"))
    messages = await messages_of(
        frames.task_updated("k", run_id="r", patch={}),
        frames.task_notification("k", run_id="r", tool_use_id="t"),
        frames.text_delta("a", parent_tool_use_id="t"),
        frames.tool_result("c", "ok", parent_tool_use_id="t"),
    )
    assert [lineage.run_of(message) for message in messages] == ["r"] * 4


@asynchronous
async def test_a_message_of_the_turns_own_or_of_a_tool_use_not_read_is_of_no_run() -> None:
    lineage = TaskLineage()
    messages = await messages_of(
        frames.text_delta("a"), frames.text_delta("a", parent_tool_use_id="unread"), frames.result()
    )
    assert [lineage.run_of(message) for message in messages] == [None] * 3


@asynchronous
async def test_a_refusal_is_of_one_run_and_not_of_the_tasks_next() -> None:
    lineage = TaskLineage()
    first = await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="t"))
    await _read_start(lineage, frames.task_started("k", run_id="r2", tool_use_id="t2"))
    lineage.refuse(first)
    assert [lineage.is_refused(run) for run in ("r1", "r2", "another", None)] == [True, False, False, False]
    assert lineage.newest_run_of("k") == "r2"


@asynchronous
async def test_a_resumed_agents_words_under_its_first_launch_are_of_its_newest_run() -> None:
    lineage = TaskLineage()
    await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="t"))
    await _read_start(lineage, frames.task_started("k", run_id="r2", tool_use_id="send"))
    (words,) = await messages_of(frames.text_delta("a", parent_tool_use_id="t"))
    assert lineage.run_of(words) == "r2"


@asynchronous
async def test_a_start_with_no_run_id_raises() -> None:
    start = frames.task_started("t", run_id="", tool_use_id="c")
    del start["run_id"]
    with pytest.raises(ValueError, match=r"^the engine started the task t with no run_id$"):
        await _read_start(TaskLineage(), start)
