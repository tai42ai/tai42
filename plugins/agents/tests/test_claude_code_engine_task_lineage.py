"""Whose a task's messages are: the task each is of, and the tasks a refused turn started."""

from __future__ import annotations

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
async def test_a_start_is_of_the_task_whose_message_made_its_call_whatever_its_launcher() -> None:
    lineage = TaskLineage()
    await _read_calls(lineage, frames.agent_call("ta"))
    await _read_start(lineage, frames.task_started("a", run_id="r", tool_use_id="ta"))
    await _read_calls(lineage, frames.agent_call("tk", by="ta"), frames.agent_call("send", name="SendMessage"))
    by_a = await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="tk", parent_task_id="a"))
    by_main = await _read_start(lineage, frames.task_started("k", run_id="r2", tool_use_id="send", parent_task_id="a"))
    assert (lineage.task_of(by_a), lineage.task_of(by_main)) == ("a", None)


@asynchronous
async def test_a_start_keeps_its_task_once_its_call_is_answered() -> None:
    lineage = TaskLineage()
    await _read_calls(lineage, frames.agent_call("ta"))
    await _read_start(lineage, frames.task_started("a", run_id="r", tool_use_id="ta"))
    await _read_calls(lineage, frames.agent_call("tk", by="ta"))
    start = await _read_start(lineage, frames.task_started("k", run_id="r1", tool_use_id="tk"))
    await _read_calls(lineage, frames.tool_result("tk", "launched", parent_tool_use_id="ta"))
    assert lineage.task_of(start) == "a"


@asynchronous
async def test_a_start_of_no_call_read_or_of_an_answered_one_is_of_no_task() -> None:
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
    assert [lineage.task_of(start) for start in (answered, unread, callless)] == [None, None, None]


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
    assert not lineage.is_undecided(None)
    lineage.refuse("k")
    assert lineage.is_undecided("k")
    lineage.admit("k")
    assert not lineage.is_undecided("k")
