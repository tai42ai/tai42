"""The projection of a loop's stream over scripted ``(mode, chunk)`` items."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, RemoveMessage, ToolMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Overwrite

from tai42_kit.llm.stream_projection import LoopEvent, project_loop_stream

_MODEL = {"langgraph_node": "model"}


async def _items(*items: Any) -> AsyncIterator[Any]:
    for item in items:
        yield item


async def _events(*items: Any, structured_tool_names: tuple[str, ...] = ()) -> list[LoopEvent]:
    return [event async for event in project_loop_stream(_items(*items), structured_tool_names=structured_tool_names)]


def _call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


async def test_a_run_of_reasoning_a_tool_call_its_result_and_an_answer() -> None:
    asking = AIMessage("", tool_calls=[_call("lookup", {"q": "x"}, "c1")], id="ai-1")
    result = ToolMessage("found x", tool_call_id="c1", name="lookup", id="tool-1")
    final = AIMessage("It is x.", id="ai-2")

    events = await _events(
        ("messages", (AIMessageChunk(content=[{"type": "reasoning", "reasoning": "think"}], id="ai-1"), _MODEL)),
        ("updates", {"model": {"messages": [asking]}}),
        ("updates", {"tools": {"messages": [result]}}),
        ("messages", (AIMessageChunk(content="It is ", id="ai-2"), _MODEL)),
        ("messages", (AIMessageChunk(content="x.", id="ai-2"), _MODEL)),
        ("updates", {"model": {"messages": [final]}}),
    )

    assert events == [
        LoopEvent("reasoning.delta", {"text": "think"}, "ai-1"),
        LoopEvent("tool.call", {"call_id": "c1", "name": "lookup", "arguments": {"q": "x"}}, "ai-1"),
        LoopEvent("tool.result", {"call_id": "c1", "name": "lookup", "ok": True, "result": "found x"}, "tool-1"),
        LoopEvent("message.delta", {"text": "It is "}, "ai-2"),
        LoopEvent("message.delta", {"text": "x."}, "ai-2"),
        LoopEvent("message.final", {"text": "It is x."}, "ai-2"),
    ]


async def test_a_failed_tool_call_is_a_result_with_its_error() -> None:
    failed = ToolMessage("tool lookup refused", tool_call_id="c1", name="lookup", status="error", id="tool-1")

    events = await _events(("updates", {"tools": [{"messages": [failed]}]}))

    assert events == [
        LoopEvent(
            "tool.result", {"call_id": "c1", "name": "lookup", "ok": False, "error": "tool lookup refused"}, "tool-1"
        )
    ]


async def test_the_rails_call_and_its_echo_are_left_out_and_the_answer_carries_the_structured_value() -> None:
    answering = AIMessage("", tool_calls=[_call("Answer", {"value": 7}, "c9")], id="ai-1")
    echo = ToolMessage("Returning structured response: {'value': 7}", tool_call_id="c9", name="Answer", id="tool-9")

    events = await _events(
        ("updates", {"model": {"messages": [answering, echo], "structured_response": {"value": 7}}}),
        structured_tool_names=("Answer",),
    )

    assert events == [LoopEvent("message.final", {"text": "", "structured": {"value": 7}}, "ai-1")]


async def test_the_whole_answer_of_a_model_that_does_not_stream_is_one_delta() -> None:
    events = await _events(("messages", (AIMessage("All of it.", id="ai-1"), _MODEL)))

    assert events == [LoopEvent("message.delta", {"text": "All of it."}, "ai-1")]


async def test_a_tool_message_on_the_messages_stream_is_no_delta() -> None:
    result = ToolMessage("found", tool_call_id="c1", name="lookup", id="tool-1")

    assert await _events(("messages", (result, {"langgraph_node": "tools"}))) == []


async def test_a_chunk_of_a_model_another_node_calls_is_no_event() -> None:
    summary = AIMessageChunk(content="a summary", id="side-1")

    events = await _events(("messages", (summary, {"langgraph_node": "SummarizationMiddleware.before_model"})))

    assert events == []


async def test_a_middleware_nodes_restatement_of_the_history_is_no_event() -> None:
    held_call = AIMessage("", tool_calls=[_call("lookup", {}, "c1")], id="ai-1")
    held_result = ToolMessage("found", tool_call_id="c1", name="lookup", id="tool-1")
    restated = [RemoveMessage(id=REMOVE_ALL_MESSAGES), held_call, held_result]

    events = await _events(("updates", {"TrimmingMiddleware.before_model": {"messages": restated}}))

    assert events == []


async def test_a_model_write_that_restates_the_history_yields_only_its_answer() -> None:
    held_call = AIMessage("", tool_calls=[_call("lookup", {}, "c1")], id="ai-1")
    held_result = ToolMessage("found", tool_call_id="c1", name="lookup", id="tool-1")
    asking = AIMessage("", tool_calls=[_call("lookup", {"q": "y"}, "c2")], id="ai-2")
    restated = [RemoveMessage(id=REMOVE_ALL_MESSAGES), held_call, held_result, asking]

    events = await _events(("updates", {"model": {"messages": restated}}))

    assert events == [
        LoopEvent("tool.call", {"call_id": "c2", "name": "lookup", "arguments": {"q": "y"}}, "ai-2"),
        LoopEvent("message.final", {"text": ""}, "ai-2"),
    ]


async def test_a_run_that_stops_on_an_interrupt_ends_with_no_final() -> None:
    asking = AIMessage("", tool_calls=[_call("ask", {}, "c1")], id="ai-1")

    events = await _events(
        ("updates", {"model": {"messages": [asking]}}),
        ("updates", {"__interrupt__": ("paused",), "SomeMiddleware.before_model": None}),
    )

    assert events == [LoopEvent("tool.call", {"call_id": "c1", "name": "ask", "arguments": {}}, "ai-1")]


async def test_a_run_that_ends_on_its_tools_results_ends_with_no_final() -> None:
    asking = AIMessage("words beside it", tool_calls=[_call("show", {}, "c1")], id="ai-1")
    result = ToolMessage("shown", tool_call_id="c1", name="show", id="tool-1")

    events = await _events(
        ("updates", {"model": {"messages": [asking]}}),
        ("updates", {"tools": {"messages": [result]}}),
        ("updates", {"StopAfterTools.before_model": {"jump_to": "end"}}),
    )

    assert events == [
        LoopEvent("tool.call", {"call_id": "c1", "name": "show", "arguments": {}}, "ai-1"),
        LoopEvent("tool.result", {"call_id": "c1", "name": "show", "ok": True, "result": "shown"}, "tool-1"),
    ]


async def test_a_structured_answer_given_beside_a_tool_is_the_final() -> None:
    answering = AIMessage("", tool_calls=[_call("Answer", {"value": 7}, "c9"), _call("lookup", {}, "c1")], id="ai-1")
    result = ToolMessage("found", tool_call_id="c1", name="lookup", id="tool-1")

    events = await _events(
        ("updates", {"model": {"messages": [answering], "structured_response": {"value": 7}}}),
        ("updates", {"tools": {"messages": [result]}}),
        structured_tool_names=("Answer",),
    )

    assert [event.name for event in events] == ["tool.call", "tool.result", "message.final"]
    assert events[-1] == LoopEvent("message.final", {"text": "", "structured": {"value": 7}}, "ai-1")


async def test_an_overwritten_messages_write_is_read_as_its_value() -> None:
    final = AIMessage("done", id="ai-1")

    events = await _events(("updates", {"model": {"messages": Overwrite(value=[final])}}))

    assert events == [LoopEvent("message.final", {"text": "done"}, "ai-1")]


async def test_a_stream_with_no_answer_ends_with_no_final() -> None:
    assert await _events(("updates", {"ModelCallLimitMiddleware.before_model": None})) == []


@pytest.mark.parametrize(
    ("item", "text"),
    [
        ("loose", "a loop stream item is not a (mode, chunk) pair: 'loose'"),
        (("custom", {}), "a loop stream item of mode 'custom' is neither updates nor messages"),
        (("messages", "chunk"), "a messages stream item is not a (message, metadata) pair: 'chunk'"),
        (("updates", ["write"]), "an updates stream item is not a node->write mapping: ['write']"),
        (("updates", {"model": "write"}), "the updates stream write of node 'model' is not a mapping: 'write'"),
    ],
    ids=["no-pair", "other-mode", "bad-chunk", "bad-updates", "bad-write"],
)
async def test_a_malformed_item_raises(item: Any, text: str) -> None:
    with pytest.raises(ValueError, match=re.escape(text)) as raised:
        await _events(item)

    assert str(raised.value) == text
