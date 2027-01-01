"""The one thread write: messages in order through ``START``, a message of a held id put in its place."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from tai42_kit.llm.thread_write import thread_line_message, write_thread_messages

from ._scripted_chat import ScriptedChatModel

_THREAD: Any = {"configurable": {"thread_id": "t-1"}}


def _graph() -> Any:
    return create_agent(ScriptedChatModel(script=[]), tools=[], checkpointer=InMemorySaver())


def _held(snapshot: Any) -> list[tuple[str, Any]]:
    return [(type(message).__name__, message.content) for message in snapshot.values["messages"]]


async def test_the_messages_land_in_the_thread_in_their_order() -> None:
    graph = _graph()

    await write_thread_messages(graph, _THREAD, [HumanMessage("one"), AIMessage("two")])
    await write_thread_messages(graph, _THREAD, [HumanMessage("three")])

    snapshot = await graph.aget_state(_THREAD)
    assert _held(snapshot) == [("HumanMessage", "one"), ("AIMessage", "two"), ("HumanMessage", "three")]
    assert snapshot.next == ("model",)


async def test_the_write_returns_the_checkpoint_it_made() -> None:
    graph = _graph()

    written = await write_thread_messages(graph, _THREAD, [HumanMessage("one")])

    head = await graph.aget_state(_THREAD)
    assert written.get("configurable", {})["checkpoint_id"] == head.config.get("configurable", {})["checkpoint_id"]


async def test_a_message_whose_id_the_thread_holds_takes_that_messages_place() -> None:
    graph = _graph()
    call = {"name": "ask", "args": {}, "id": "c1", "type": "tool_call"}
    held = [
        HumanMessage("q", id="m1"),
        AIMessage("", tool_calls=[call], id="m2"),
        ToolMessage("waiting", tool_call_id="c1", name="ask", id="m3"),
        AIMessage("after", id="m4"),
    ]
    await write_thread_messages(graph, _THREAD, held)

    await write_thread_messages(graph, _THREAD, [ToolMessage("the answer", tool_call_id="c1", name="ask", id="m3")])

    snapshot = await graph.aget_state(_THREAD)
    assert [message.id for message in snapshot.values["messages"]] == ["m1", "m2", "m3", "m4"]
    assert snapshot.values["messages"][2].content == "the answer"


async def test_a_write_from_a_checkpoint_leaves_what_stood_after_it_out_of_the_conversation() -> None:
    graph = _graph()
    first = await write_thread_messages(graph, _THREAD, [HumanMessage("one")])
    await write_thread_messages(graph, _THREAD, [HumanMessage("two")])

    await write_thread_messages(graph, first, [HumanMessage("instead")])

    assert _held(await graph.aget_state(_THREAD)) == [("HumanMessage", "one"), ("HumanMessage", "instead")]


async def test_a_write_of_no_message_raises() -> None:
    with pytest.raises(ValueError, match=r"^a thread write needs at least one message$"):
        await write_thread_messages(_graph(), _THREAD, [])


class _UnwritableSaver(InMemorySaver):
    """A saver whose every checkpoint write raises."""

    async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        raise RuntimeError("the saver cannot write")


async def test_a_saver_that_raises_ends_the_write_with_its_error() -> None:
    graph = create_agent(ScriptedChatModel(script=[]), tools=[], checkpointer=_UnwritableSaver())

    with pytest.raises(RuntimeError) as raised:
        await write_thread_messages(graph, _THREAD, [HumanMessage("one")])

    assert raised.value.args == ("the saver cannot write",)


def test_a_user_line_is_a_human_message_and_an_assistant_line_an_ai_message() -> None:
    user = thread_line_message("user", [{"type": "text", "text": "hi"}])
    assistant = thread_line_message("assistant", "hello")

    assert isinstance(user, HumanMessage)
    assert user.content == [{"type": "text", "text": "hi"}]
    assert isinstance(assistant, AIMessage)
    assert assistant.content == "hello"


def test_a_line_of_another_role_raises() -> None:
    with pytest.raises(ValueError, match=r"^a thread line has role user or assistant, not 'system'$"):
        thread_line_message("system", "x")  # pyright: ignore[reportArgumentType] - a role outside the two a line has is given to be refused
