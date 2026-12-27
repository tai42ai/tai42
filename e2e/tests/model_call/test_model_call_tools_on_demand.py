"""A model call's tools on demand over a reach of a hundred tools.

Over ``model_call_stack``, whose ``e2e_reach_<nnn>`` tools make a reach of a hundred: the system prompt's block
names every tool of the reach and every request carries ``tool_search`` and ``call_tool`` alone, the same bytes
before and after a search; ``tool_search`` answers its matches' definitions; a tool called through ``call_tool``
is that tool in the run's events, and is given its arguments beside a native structured answer too; a tool found
on a thread is called in the next call without another search; a call with arguments the tool's schema refuses is
the tool's error; a tool named as one of the loop's two is refused as a duplicate; the refusals of the two are
the tools' errors; an empty reach binds nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from tai42_kit.llm.tools_on_demand import CALL_TOOL_NAME, TOOL_SEARCH_NAME, TOOLS_ON_DEMAND_PROMPT

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.reach_tool_names import REACH_TOOL_PREFIX, REACH_TOOLS, reach_tool_name

from ._model_call_support import called, message_text, refused, sent_messages, streamed, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "setting:checkpoint:redis")

_REACH = [f"{REACH_TOOL_PREFIX}*"]
_LOOP_TOOLS = [TOOL_SEARCH_NAME, CALL_TOOL_NAME]
_PLACE = {
    "title": "Place",
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}


def _reach_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A scripted turn that calls the reach tool ``name``."""
    return {"tool_call": {"name": CALL_TOOL_NAME, "arguments": {"name": name, "arguments": json.dumps(arguments)}}}


def _request_tools(llm_stub: LlmStub, index: int) -> dict[str, dict[str, Any]]:
    """The tools the ``index``-th model request carried, by name."""
    return {tool["function"]["name"]: tool["function"] for tool in llm_stub.requests[index].get("tools") or []}


def _system_text(llm_stub: LlmStub, index: int = 0) -> str:
    return "\n".join(
        message_text(message)
        for message in sent_messages(llm_stub, index)
        if message["role"] in ("system", "developer")
    )


async def test_the_prompt_block_names_every_tool_and_the_request_carries_the_loop_s_two_tools_alone(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"content": "listed"}])

    await called(model_call_stack.api(), {"input": text_input(uniq("what can you do")), "tools": _REACH})

    system = _system_text(llm_stub)
    assert TOOLS_ON_DEMAND_PROMPT in system
    for index in range(REACH_TOOLS):
        assert f"- {reach_tool_name(index)}: Reach tool number {index}: answers its word." in system
    assert list(_request_tools(llm_stub, 0)) == _LOOP_TOOLS


async def test_a_found_tool_is_called_through_call_tool_and_every_request_carries_the_same_tools(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    wanted, word = reach_tool_name(42), uniq("word")
    llm_stub.reset()
    llm_stub.script(
        [
            {"tool_call": {"name": TOOL_SEARCH_NAME, "arguments": {"query": wanted}}},
            _reach_call(wanted, {"word": word}),
            {"content": "found and called"},
        ]
    )

    frames = await streamed(model_call_stack.api(), {"input": text_input(uniq("find it")), "tools": _REACH})

    assert frames[-1][1]["answer"] == "found and called"
    first, second, third = (json.dumps(request["tools"]) for request in llm_stub.requests)
    assert first == second == third
    searched, answered = tool_messages(sent_messages(llm_stub))
    (definition,) = json.loads(searched)
    assert definition["name"] == wanted
    assert "word" in definition["input_schema"]["properties"]
    assert word in answered
    (_, sent) = [message["tool_calls"][0]["function"] for message in sent_messages(llm_stub) if "tool_calls" in message]
    assert (sent["name"], json.loads(sent["arguments"])) == (
        CALL_TOOL_NAME,
        {"name": wanted, "arguments": json.dumps({"word": word})},
    )
    events = [(event, data["name"]) for event, data in frames if event in ("tool.call", "tool.result")]
    assert events == [
        ("tool.call", TOOL_SEARCH_NAME),
        ("tool.result", TOOL_SEARCH_NAME),
        ("tool.call", wanted),
        ("tool.result", wanted),
    ]


async def test_a_found_tool_is_given_its_arguments_beside_a_native_structured_answer(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    wanted, word = reach_tool_name(5), uniq("word")
    llm_stub.reset()
    llm_stub.script([_reach_call(wanted, {"word": word}), {"content": json.dumps({"city": word})}])

    body = await called(
        model_call_stack.api(),
        {"input": text_input(uniq("call it")), "tools": _REACH, "response_format": _PLACE},
    )

    assert body["answer"] == {"city": word}
    call_tool = _request_tools(llm_stub, 0)[CALL_TOOL_NAME]
    assert (call_tool["strict"], call_tool["parameters"]["properties"]["arguments"]["type"]) == (True, "string")
    (answered,) = tool_messages(sent_messages(llm_stub))
    assert word in answered
    (sent,) = [message["tool_calls"][0]["function"] for message in sent_messages(llm_stub) if "tool_calls" in message]
    assert (sent["name"], json.loads(sent["arguments"])) == (
        CALL_TOOL_NAME,
        {"name": wanted, "arguments": json.dumps({"word": word})},
    )


async def test_a_tool_found_on_a_thread_is_called_in_the_next_call_without_another_search(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, thread, wanted, word = model_call_stack.api(), uniq("thread"), reach_tool_name(7), uniq("word")
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": TOOL_SEARCH_NAME, "arguments": {"query": wanted}}}, {"content": "found"}])
    await called(api, {"input": text_input(uniq("find it")), "tools": _REACH, "thread": thread})
    before = json.dumps(llm_stub.requests[0]["tools"])

    llm_stub.reset()
    llm_stub.script([_reach_call(wanted, {"word": word}), {"content": "called"}])
    await called(api, {"input": text_input(uniq("call it")), "tools": _REACH, "thread": thread})

    assert json.dumps(llm_stub.requests[0]["tools"]) == before
    searched, answered = tool_messages(sent_messages(llm_stub))
    assert wanted in searched
    assert word in answered


async def test_a_call_of_a_tool_never_searched_for_with_refused_arguments_is_the_tool_s_error(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    unsearched = reach_tool_name(3)
    llm_stub.reset()
    llm_stub.script([_reach_call(unsearched, {}), {"content": "went on"}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("call it blind")), "tools": _REACH})

    assert body["answer"] == "went on"
    (answered,) = tool_messages(sent_messages(llm_stub))
    assert f"Error calling tool {unsearched!r}: invalid arguments: " in answered, answered


async def test_a_reach_tool_named_tool_search_is_refused_as_a_duplicate(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()

    answer = await refused(model_call_stack.api(), {"input": text_input(uniq("search")), "tools": [TOOL_SEARCH_NAME]})

    assert answer == (400, f"duplicate tool name {TOOL_SEARCH_NAME}")
    assert llm_stub.requests == []


async def test_a_preset_named_call_tool_is_refused_as_a_duplicate(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    preset = {"name": CALL_TOOL_NAME, "base_tool": "e2e_echo", "description": "echoes", "fixed_kwargs": {}}
    llm_stub.reset()

    answer = await refused(model_call_stack.api(), {"input": text_input(uniq("call")), "presets": [preset]})

    assert answer == (400, f"duplicate tool name {CALL_TOOL_NAME}")
    assert llm_stub.requests == []


@pytest.mark.parametrize(
    ("tool", "arguments", "error"),
    [
        (
            TOOL_SEARCH_NAME,
            {"query": reach_tool_name(1), "max_results": 11},
            "max_results is above the bound (10)",
        ),
        (TOOL_SEARCH_NAME, {"query": ""}, "query is empty"),
        (CALL_TOOL_NAME, {"name": "e2e_echo", "arguments": "{}"}, "tool e2e_echo is not in this model call's reach"),
        (
            CALL_TOOL_NAME,
            {"name": reach_tool_name(1), "arguments": "word"},
            "call_tool takes the name of a listed tool and its arguments as a JSON object, written as text",
        ),
    ],
    ids=["max-results-above-the-bound", "empty-query", "name-outside-the-reach", "arguments-no-object-as-text"],
)
async def test_the_loop_s_tools_refusals_are_the_tool_s_errors(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], tool: str, arguments: dict, error: str
) -> None:
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": tool, "arguments": arguments}}, {"content": "went on"}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("call badly")), "tools": _REACH})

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
