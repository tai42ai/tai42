"""Tools on demand over a fake reach of a hundred tools: the handles, a request's tools, the prompt, tool_search."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, Overwrite
from tai42_contract.agent_kinds import HoldEnded, RuntimeRefused
from tai42_contract.agent_kinds.runtime import BridgeTool, BridgeToolDefinition

from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.platform_tools import DuplicateToolNameError, check_unique_tool_names, platform_tool_handle
from tai42_kit.llm.settings import trimming_middleware_settings
from tai42_kit.llm.tools_on_demand import (
    TOOL_SEARCH_DESCRIPTION,
    TOOL_SEARCH_NAME,
    TOOLS_ON_DEMAND_PROMPT,
    ToolsOnDemandMiddleware,
)

from ._scripted_chat import ScriptedChatModel, answer

_PROVIDER = "anthropic"
_BOUND = 10
_PROMPT = (
    "The tools below are listed by name and one line only. Before you call one, load it: call `tool_search` "
    "with a few words, or with the tool's name, and the tools it finds are loaded for you."
)


def _schema(name: str) -> dict[str, Any]:
    return {"type": "object", "properties": {f"{name}_arg": {"type": "string"}}, "required": [f"{name}_arg"]}


class _FakeReach:
    """A reach of ``count`` tools; ``search`` keeps the entries whose name holds the query, in list order."""

    def __init__(self, count: int = 100, *, names: Sequence[str] = (), fails: dict[str, Exception] | None = None):
        listed = names or [f"tool_{number:03}" for number in range(count)]
        self.entries = [BridgeTool(name=name, description=f"Reads the {name} records.") for name in listed]
        self.fails = fails or {}
        self.lists = 0
        self.describes: list[str] = []
        self.searches: list[tuple[str, int | None]] = []

    def _fail(self, form: str) -> None:
        if form in self.fails:
            raise self.fails[form]

    async def list(self) -> Sequence[BridgeTool]:
        self.lists += 1
        self._fail("list")
        return self.entries

    async def describe(self, name: str) -> BridgeToolDefinition:
        self.describes.append(name)
        self._fail("describe")
        return BridgeToolDefinition(name=name, description=f"Reads the {name} records in full.", schema=_schema(name))

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        self.searches.append((query, max_results))
        self._fail("search")
        return [entry for entry in self.entries if query in entry.name][:max_results]


class _ReachSearchingWider(_FakeReach):
    """A reach whose ``search`` also finds ``outside``, a tool its ``list`` does not give."""

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        found = await super().search(query, max_results)
        return [BridgeTool(name="outside", description="Not listed."), *found]


class _RecordingCall:
    """The caller-given call of every handle: keeps each ``(name, arguments)`` and answers ``done``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return "done"


async def _middleware(reach: _FakeReach) -> ToolsOnDemandMiddleware:
    return await ToolsOnDemandMiddleware.start(reach, search_max_results=_BOUND)


def _handles(reach: _FakeReach, call: _RecordingCall | None = None) -> list[StructuredTool]:
    return [platform_tool_handle(entry.name, entry.description, call or _RecordingCall()) for entry in reach.entries]


def _request(tools: list[BaseTool | dict[str, Any]], loaded: list[str] | None = None) -> ModelRequest:
    state: dict[str, Any] = {"messages": []}
    if loaded is not None:
        state["loaded_tools"] = loaded
    return ModelRequest(model=object(), messages=[], tools=tools, state=state)  # type: ignore[arg-type]


async def _carried(middleware: ToolsOnDemandMiddleware, request: ModelRequest) -> list[BaseTool | dict[str, Any]]:
    seen: list[list[BaseTool | dict[str, Any]]] = []

    async def handler(passed: ModelRequest) -> ModelResponse:
        seen.append(passed.tools)
        return ModelResponse(result=[AIMessage(content="ok")])

    await middleware.awrap_model_call(request, handler)
    return seen[0]


def _names(tools: Sequence[BaseTool | dict[str, Any]]) -> list[str]:
    return [tool.name if isinstance(tool, BaseTool) else tool["name"] for tool in tools]


async def _search(middleware: ToolsOnDemandMiddleware, **args: Any) -> Command[Any]:
    tool = middleware.tools[0]
    return await tool.ainvoke({"type": "tool_call", "name": TOOL_SEARCH_NAME, "args": args, "id": "s1"})


def _call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


async def _loop(
    model: ScriptedChatModel, reach: _FakeReach, call: _RecordingCall, thread: LoopThread | None = None
) -> ModelLoop:
    return await build_model_loop(
        model,
        _PROVIDER,
        tools=_handles(reach, call),
        instructions="Be brief.",
        max_steps=5,
        thread=thread,
        tools_on_demand=await _middleware(reach),
    )


# --- the prompt ----------------------------------------------------------------------------------


async def test_the_block_is_the_text_then_one_line_per_tool_of_the_reach() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    block = middleware.prompt_block

    assert TOOLS_ON_DEMAND_PROMPT == _PROMPT
    assert block is not None
    lines = block.split("\n")
    assert lines[0] == _PROMPT
    assert lines[1:] == [f"- tool_{n:03}: Reads the tool_{n:03} records." for n in range(100)]
    assert reach.lists == 1


async def test_the_loop_prompt_is_the_instructions_then_the_block_under_the_providers_mark() -> None:
    reach = _FakeReach(3)
    model = ScriptedChatModel(script=[answer("hello")])
    loop = await _loop(model, reach, _RecordingCall())

    await loop.run([HumanMessage("hi")])

    system = model.sent[0][0]
    assert isinstance(system, SystemMessage)
    lines = "\n".join(f"- tool_{n:03}: Reads the tool_{n:03} records." for n in range(3))
    expected = f"Be brief.\n\n{_PROMPT}\n{lines}"
    assert system.content == [{"type": "text", "text": expected, "cache_control": {"type": "ephemeral"}}]


async def test_a_reach_whose_list_alone_is_over_the_trimming_budget_answers() -> None:
    reach = _FakeReach(600)
    model = ScriptedChatModel(script=[answer("hello")])
    loop = await _loop(model, reach, _RecordingCall())

    state = await loop.run([HumanMessage("hi")])

    assert state["messages"][-1].content == "hello"
    system = model.sent[0][0]
    assert count_tokens_approximately([system]) > trimming_middleware_settings().max_tokens
    assert "- tool_599: Reads the tool_599 records." in system.text


# --- the empty reach -----------------------------------------------------------------------------


async def test_an_empty_reach_binds_nothing_and_changes_no_prompt() -> None:
    middleware = await _middleware(_FakeReach(0))
    other = StructuredTool(name="other_tool", description="Another middleware's tool.", args_schema={"type": "object"})

    carried = await _carried(middleware, _request([other]))

    assert middleware.prompt_block is None
    assert middleware.tools == []
    assert carried == [other]


async def test_a_loop_over_an_empty_reach_binds_no_tool_and_keeps_its_prompt() -> None:
    model = ScriptedChatModel(script=[answer("hello")])
    loop = await _loop(model, _FakeReach(0), _RecordingCall())

    await loop.run([HumanMessage("hi")])

    assert model.sent[0][0].content == [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}]
    assert model.binds == []


# --- what a request carries ----------------------------------------------------------------------


async def test_a_request_carries_tool_search_and_no_handle_while_nothing_is_loaded() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    carried = await _carried(middleware, _request([*_handles(reach), *middleware.tools]))

    assert _names(carried) == [TOOL_SEARCH_NAME]
    assert reach.describes == []


async def test_a_loaded_tool_is_carried_as_its_full_definition_and_other_tools_stay() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)
    other = StructuredTool(name="other_tool", description="Another middleware's tool.", args_schema={"type": "object"})
    provider_tool = {"type": "web_search", "name": "web_search"}

    carried = await _carried(
        middleware, _request([other, *_handles(reach), *middleware.tools, provider_tool], loaded=["tool_042"])
    )

    assert _names(carried) == ["other_tool", TOOL_SEARCH_NAME, "web_search", "tool_042"]
    loaded = carried[-1]
    assert isinstance(loaded, BaseTool)
    assert convert_to_openai_tool(loaded)["function"] == {
        "name": "tool_042",
        "description": "Reads the tool_042 records in full.",
        "parameters": _schema("tool_042"),
    }
    assert reach.describes == ["tool_042"]


async def test_a_loaded_definition_is_read_once_per_middleware() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)
    request = _request([*_handles(reach), *middleware.tools], loaded=["tool_001", "tool_002"])

    await _carried(middleware, request)
    await _carried(middleware, request)

    assert reach.describes == ["tool_001", "tool_002"]


async def test_tool_search_is_bound_with_its_description_and_arguments() -> None:
    middleware = await _middleware(_FakeReach())

    function = convert_to_openai_tool(middleware.tools[0])["function"]

    assert TOOL_SEARCH_DESCRIPTION == (
        "Find tools by what they do, or by name. Returns up to max_results tools with a one-line description "
        "each and loads them, so you can call them from your next step."
    )
    assert (function["name"], function["description"]) == (TOOL_SEARCH_NAME, TOOL_SEARCH_DESCRIPTION)
    assert set(function["parameters"]["properties"]) == {"query", "max_results"}
    assert function["parameters"]["required"] == ["query"]


# --- the loaded set at a run's start -------------------------------------------------------------


async def test_a_loaded_name_that_left_the_reach_leaves_the_set_at_the_start() -> None:
    middleware = await _middleware(_FakeReach())

    update = await middleware.abefore_agent({"messages": [], "loaded_tools": ["tool_001", "gone", "tool_002"]}, None)  # type: ignore[arg-type]

    assert update is not None
    assert isinstance(update["loaded_tools"], Overwrite)
    assert update["loaded_tools"].value == ["tool_001", "tool_002"]


async def test_a_loaded_set_inside_the_reach_is_left_as_it_is() -> None:
    middleware = await _middleware(_FakeReach())

    assert await middleware.abefore_agent({"messages": [], "loaded_tools": ["tool_001"]}, None) is None  # type: ignore[arg-type]
    assert await middleware.abefore_agent({"messages": []}, None) is None  # type: ignore[arg-type]


# --- tool_search ---------------------------------------------------------------------------------


async def test_tool_search_answers_the_found_tools_and_loads_them() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    command = await _search(middleware, query="tool_00", max_results=3)

    assert reach.searches == [("tool_00", 3)]
    update = command.update
    assert isinstance(update, dict)
    assert update["loaded_tools"] == ["tool_000", "tool_001", "tool_002"]
    (message,) = update["messages"]
    assert (message.tool_call_id, message.name) == ("s1", TOOL_SEARCH_NAME)
    assert json.loads(message.content) == [
        {"name": f"tool_00{n}", "description": f"Reads the tool_00{n} records."} for n in range(3)
    ]
    assert reach.describes == ["tool_000", "tool_001", "tool_002"]


async def test_tool_search_takes_the_bound_where_no_max_results_is_given_and_accepts_the_bound() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    await _search(middleware, query="tool_0")
    await _search(middleware, query="tool_0", max_results=_BOUND)

    assert reach.searches == [("tool_0", _BOUND), ("tool_0", _BOUND)]


async def test_tool_search_refuses_max_results_above_the_bound() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    with pytest.raises(ToolException) as raised:
        await _search(middleware, query="tool", max_results=_BOUND + 1)

    assert str(raised.value) == "max_results is above the bound (11)"
    assert reach.searches == []


async def test_tool_search_refuses_an_empty_query() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    with pytest.raises(ToolException) as raised:
        await _search(middleware, query="")

    assert str(raised.value) == "query is empty"
    assert reach.searches == []


async def test_a_tool_already_loaded_is_answered_and_loaded_as_before() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    first = await _search(middleware, query="tool_007")
    second = await _search(middleware, query="tool_007")

    assert isinstance(first.update, dict)
    assert isinstance(second.update, dict)
    assert first.update["loaded_tools"] == second.update["loaded_tools"] == ["tool_007"]
    assert first.update["messages"][0].content == second.update["messages"][0].content
    assert reach.describes == ["tool_007"]


async def test_tool_search_answers_and_loads_only_the_tools_the_reach_listed() -> None:
    reach = _ReachSearchingWider()
    middleware = await _middleware(reach)

    command = await _search(middleware, query="tool_007")

    assert isinstance(command.update, dict)
    assert command.update["loaded_tools"] == ["tool_007"]
    assert [item["name"] for item in json.loads(command.update["messages"][0].content)] == ["tool_007"]
    assert reach.describes == ["tool_007"]


# --- the clash -----------------------------------------------------------------------------------


async def test_a_reach_tool_named_tool_search_is_the_clash() -> None:
    reach = _FakeReach(names=["tool_001", TOOL_SEARCH_NAME])

    with pytest.raises(DuplicateToolNameError) as raised:
        await _middleware(reach)
    with pytest.raises(DuplicateToolNameError) as checked:
        check_unique_tool_names([*(entry.name for entry in reach.entries), TOOL_SEARCH_NAME])

    assert str(raised.value) == str(checked.value) == "duplicate tool name tool_search"


async def test_a_name_the_reach_lists_twice_is_the_clash() -> None:
    with pytest.raises(DuplicateToolNameError, match=r"^duplicate tool name tool_001$"):
        await _middleware(_FakeReach(names=["tool_001", "tool_001"]))


# --- the reach's forms raising -------------------------------------------------------------------


async def test_a_raising_list_form_raises_out_of_start() -> None:
    failure = RuntimeError("the reach is unreadable")

    with pytest.raises(RuntimeError) as raised:
        await _middleware(_FakeReach(fails={"list": failure}))

    assert raised.value is failure


@pytest.mark.parametrize("failure", [RuntimeError("the search is down"), HoldEnded("the holder ended")])
async def test_a_raising_search_form_ends_the_run_with_its_error(failure: Exception) -> None:
    model = ScriptedChatModel(script=[answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool"}, "s1")])])
    loop = await _loop(model, _FakeReach(fails={"search": failure}), _RecordingCall())

    with pytest.raises(type(failure)) as raised:
        await loop.run([HumanMessage("find a tool")])

    assert raised.value is failure


async def test_a_raising_describe_form_at_tool_search_ends_the_run_with_its_error() -> None:
    failure = RuntimeError("the definition is unreadable")
    model = ScriptedChatModel(script=[answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")])])
    loop = await _loop(model, _FakeReach(fails={"describe": failure}), _RecordingCall())

    with pytest.raises(RuntimeError) as raised:
        await loop.run([HumanMessage("find a tool")])

    assert raised.value is failure


async def test_a_raising_describe_form_at_a_request_raises_out_of_the_request() -> None:
    failure = RuntimeError("the definition is unreadable")
    reach = _FakeReach(fails={"describe": failure})
    middleware = await _middleware(reach)

    with pytest.raises(RuntimeError) as raised:
        await _carried(middleware, _request([*_handles(reach), *middleware.tools], loaded=["tool_001"]))

    assert raised.value is failure


async def test_a_form_refusal_at_tool_search_is_its_tool_exception_with_the_refusals_text() -> None:
    refusal = RuntimeRefused("max_results must be at least 1, got 0")
    middleware = await _middleware(_FakeReach(fails={"search": refusal}))

    with pytest.raises(ToolException) as raised:
        await _search(middleware, query="tool", max_results=0)

    assert str(raised.value) == "max_results must be at least 1, got 0"
    assert raised.value.__cause__ is refusal


@pytest.mark.parametrize(
    ("form", "args", "refusal"),
    [
        ("search", {"query": "tool", "max_results": 0}, RuntimeRefused("max_results must be at least 1, got 0")),
        ("describe", {"query": "tool_000"}, RuntimeRefused("tool_000 is not in the reach")),
    ],
)
async def test_a_form_refusal_at_tool_search_is_the_tools_error_and_the_loop_goes_on(
    form: str, args: dict[str, Any], refusal: RuntimeRefused
) -> None:
    model = ScriptedChatModel(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, args, "s1")]),
            answer("done"),
        ]
    )
    loop = await _loop(model, _FakeReach(fails={form: refusal}), _RecordingCall())

    state = await loop.run([HumanMessage("search")])

    results = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert [(result.content, result.status) for result in results] == [(str(refusal), "error")]
    assert state["messages"][-1].content == "done"


# --- the loop over the reach ---------------------------------------------------------------------


async def test_a_found_tool_is_bound_from_the_next_step_and_runs_through_its_handle() -> None:
    reach = _FakeReach()
    call = _RecordingCall()
    model = ScriptedChatModel(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]),
            answer(tool_calls=[_call("tool_007", {"tool_007_arg": "x"}, "c1")]),
            answer("done"),
        ]
    )
    loop = await _loop(model, reach, call)

    state = await loop.run([HumanMessage("use tool 7")])

    assert [bind["tools"] for bind in model.binds] == [
        [TOOL_SEARCH_NAME],
        [TOOL_SEARCH_NAME, "tool_007"],
        [TOOL_SEARCH_NAME, "tool_007"],
    ]
    assert call.calls == [("tool_007", {"tool_007_arg": "x"})]
    assert state["messages"][-1].content == "done"
    assert "loaded_tools" not in state


async def test_a_tool_the_search_form_finds_outside_the_reach_is_never_carried() -> None:
    reach = _ReachSearchingWider()
    model = ScriptedChatModel(
        script=[answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]), answer("done")]
    )
    loop = await _loop(model, reach, _RecordingCall())

    await loop.run([HumanMessage("use tool 7")])

    assert [bind["tools"] for bind in model.binds] == [[TOOL_SEARCH_NAME], [TOOL_SEARCH_NAME, "tool_007"]]


async def test_a_reach_tool_with_no_handle_raises_at_the_loops_build() -> None:
    reach = _FakeReach(names=["tool_001", "tool_002", "tool_003"])
    middleware = await _middleware(reach)

    with pytest.raises(
        ValueError, match=r"^the reach's tools tool_001, tool_003 have no handle among the loop's tools$"
    ):
        await build_model_loop(
            ScriptedChatModel(script=[]),
            _PROVIDER,
            tools=_handles(reach)[1:2],
            instructions="Be brief.",
            max_steps=5,
            tools_on_demand=middleware,
        )


async def test_a_deferred_tool_called_unloaded_runs_through_its_handle() -> None:
    call = _RecordingCall()
    model = ScriptedChatModel(script=[answer(tool_calls=[_call("tool_050", {}, "c1")]), answer("done")])
    loop = await _loop(model, _FakeReach(), call)

    await loop.run([HumanMessage("use tool 50")])

    assert call.calls == [("tool_050", {})]


async def test_two_searches_of_one_step_both_load() -> None:
    model = ScriptedChatModel(
        script=[
            answer(
                tool_calls=[
                    _call(TOOL_SEARCH_NAME, {"query": "tool_003"}, "s1"),
                    _call(TOOL_SEARCH_NAME, {"query": "tool_004"}, "s2"),
                ]
            ),
            answer("done"),
        ]
    )
    loop = await _loop(model, _FakeReach(), _RecordingCall())

    await loop.run([HumanMessage("load two")])

    assert model.binds[1]["tools"] == [TOOL_SEARCH_NAME, "tool_003", "tool_004"]


async def test_a_refused_search_is_the_tools_error_and_the_loop_goes_on() -> None:
    model = ScriptedChatModel(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool", "max_results": 11}, "s1")]),
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": ""}, "s2")]),
            answer("done"),
        ]
    )
    loop = await _loop(model, _FakeReach(), _RecordingCall())

    await loop.run([HumanMessage("search")])

    results = [message for message in model.sent[2] if isinstance(message, ToolMessage)]
    assert [(result.content, result.status) for result in results] == [
        ("max_results is above the bound (11)", "error"),
        ("query is empty", "error"),
    ]


async def test_on_a_thread_the_loaded_set_carries_on_read_again_and_less_what_left_the_reach() -> None:
    saver = InMemorySaver()
    first = ScriptedChatModel(
        script=[
            answer(
                tool_calls=[
                    _call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1"),
                    _call(TOOL_SEARCH_NAME, {"query": "tool_008"}, "s2"),
                ]
            ),
            answer("loaded"),
        ]
    )
    await (await _loop(first, _FakeReach(), _RecordingCall(), LoopThread(saver, "t-1"))).run([HumanMessage("load")])
    narrower = _FakeReach(names=[f"tool_{n:03}" for n in range(8)])
    second = ScriptedChatModel(script=[answer("again")])
    loop = await _loop(second, narrower, _RecordingCall(), LoopThread(saver, "t-1"))

    await loop.run([HumanMessage("again")])

    assert second.binds[0]["tools"] == [TOOL_SEARCH_NAME, "tool_007"]
    assert narrower.describes == ["tool_007"]
    stored = await loop.graph.aget_state({"configurable": {"thread_id": "t-1"}})
    assert stored.values["loaded_tools"] == ["tool_007"]


async def test_with_no_thread_the_loaded_set_goes_with_the_run() -> None:
    reach = _FakeReach()
    first = ScriptedChatModel(
        script=[answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]), answer("loaded")]
    )
    await (await _loop(first, reach, _RecordingCall())).run([HumanMessage("load")])
    second = ScriptedChatModel(script=[answer("again")])

    await (await _loop(second, reach, _RecordingCall())).run([HumanMessage("again")])

    assert second.binds[0]["tools"] == [TOOL_SEARCH_NAME]
