"""A model call's tools on demand over a reach of a hundred tools.

Over ``model_call_stack``, whose ``e2e_reach_<nnn>`` tools make a reach of a hundred: the system prompt's block
names every tool of the reach and the request carries ``tool_search`` alone; ``tool_search`` loads its matches and
the next request carries a loaded tool's definition; a loaded tool stays loaded in the next call on the thread; a
call of an unloaded tool with arguments its schema refuses is the tool's error; a reach tool named ``tool_search``
is refused as a duplicate; ``tool_search``'s two refusals are the tool's errors; an empty reach binds nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_kit.llm.tools_on_demand import TOOL_SEARCH_NAME, TOOLS_ON_DEMAND_PROMPT

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.reach_tool_names import REACH_TOOL_PREFIX, REACH_TOOLS, reach_tool_name

from ._model_call_support import called, message_text, refused, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "setting:checkpoint:redis")

_REACH = [f"{REACH_TOOL_PREFIX}*"]


def _request_tools(llm_stub: LlmStub, index: int) -> dict[str, dict[str, Any]]:
    """The tools the ``index``-th model request carried, by name."""
    return {tool["function"]["name"]: tool["function"] for tool in llm_stub.requests[index].get("tools") or []}


def _system_text(llm_stub: LlmStub, index: int = 0) -> str:
    return "\n".join(
        message_text(message)
        for message in sent_messages(llm_stub, index)
        if message["role"] in ("system", "developer")
    )


async def test_the_prompt_block_names_every_tool_and_the_request_carries_tool_search_alone(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"content": "listed"}])

    await called(model_call_stack.api(), {"input": text_input(uniq("what can you do")), "tools": _REACH})

    system = _system_text(llm_stub)
    assert TOOLS_ON_DEMAND_PROMPT in system
    for index in range(REACH_TOOLS):
        assert f"- {reach_tool_name(index)}: Reach tool number {index}: answers its word." in system
    assert list(_request_tools(llm_stub, 0)) == [TOOL_SEARCH_NAME]


async def test_tool_search_loads_its_match_and_the_next_request_carries_its_definition(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    wanted, word = reach_tool_name(42), uniq("word")
    llm_stub.reset()
    llm_stub.script(
        [
            {"tool_call": {"name": TOOL_SEARCH_NAME, "arguments": {"query": wanted}}},
            {"tool_call": {"name": wanted, "arguments": {"word": word}}},
            {"content": "found and called"},
        ]
    )

    body = await called(model_call_stack.api(), {"input": text_input(uniq("find it")), "tools": _REACH})

    assert body["answer"] == "found and called"
    assert wanted not in _request_tools(llm_stub, 0)
    loaded = _request_tools(llm_stub, 1)
    assert set(loaded) == {TOOL_SEARCH_NAME, wanted}
    assert "word" in loaded[wanted]["parameters"]["properties"]
    searched, answered = tool_messages(sent_messages(llm_stub))
    assert wanted in searched
    assert word in answered


async def test_a_tool_loaded_on_a_thread_is_still_loaded_in_the_next_call(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, thread, wanted = model_call_stack.api(), uniq("thread"), reach_tool_name(7)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": TOOL_SEARCH_NAME, "arguments": {"query": wanted}}}, {"content": "loaded"}])
    await called(api, {"input": text_input(uniq("load it")), "tools": _REACH, "thread": thread})

    llm_stub.reset()
    llm_stub.script([{"content": "still there"}])
    await called(api, {"input": text_input(uniq("is it there")), "tools": _REACH, "thread": thread})

    assert set(_request_tools(llm_stub, 0)) == {TOOL_SEARCH_NAME, wanted}


async def test_a_call_of_an_unloaded_tool_with_refused_arguments_is_the_tool_s_error(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    unloaded = reach_tool_name(3)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": unloaded, "arguments": {}}}, {"content": "went on"}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("call it blind")), "tools": _REACH})

    assert body["answer"] == "went on"
    (answered,) = tool_messages(sent_messages(llm_stub))
    assert f"Error calling tool {unloaded!r}: invalid arguments: " in answered, answered


async def test_a_reach_tool_named_tool_search_is_refused_as_a_duplicate(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()

    answer = await refused(model_call_stack.api(), {"input": text_input(uniq("search")), "tools": [TOOL_SEARCH_NAME]})

    assert answer == (400, f"duplicate tool name {TOOL_SEARCH_NAME}")
    assert llm_stub.requests == []


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"query": reach_tool_name(1), "max_results": 11}, "max_results is above the bound (11)"),
        ({"query": ""}, "query is empty"),
    ],
    ids=["max-results-above-the-bound", "empty-query"],
)
async def test_tool_search_s_refusals_are_the_tool_s_errors(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], arguments: dict, error: str
) -> None:
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": TOOL_SEARCH_NAME, "arguments": arguments}}, {"content": "went on"}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("search badly")), "tools": _REACH})

    assert body["answer"] == "went on"
    (answered,) = tool_messages(sent_messages(llm_stub))
    assert error in answered, answered


async def test_an_empty_reach_binds_nothing(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"content": "no tools"}])

    await called(model_call_stack.api(), {"input": text_input(uniq("anything")), "tools": ["e2e_no_tool_matches_*"]})

    assert _request_tools(llm_stub, 0) == {}
    assert TOOLS_ON_DEMAND_PROMPT not in _system_text(llm_stub)
