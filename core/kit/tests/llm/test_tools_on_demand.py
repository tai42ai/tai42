"""Tools on demand over a fake reach of a hundred tools: the prompt, a request's tools and messages, the two tools."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Annotated, Any, NotRequired

import pytest
from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import ModelRequest, ModelResponse, PrivateStateAttr
from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import interrupt
from pydantic import PrivateAttr, SecretStr
from tai42_contract.agent_kinds import HoldEnded, RuntimeRefused
from tai42_contract.agent_kinds.runtime import BridgeTool, BridgeToolDefinition

from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.platform_tools import DuplicateToolNameError, check_unique_tool_names, platform_tool_handle
from tai42_kit.llm.settings import (
    context_editing_settings,
    context_overflow_settings,
    trimming_middleware_settings,
)
from tai42_kit.llm.structured_rail import structured_output_rail
from tai42_kit.llm.tools_on_demand import (
    CALL_TOOL_DESCRIPTION,
    CALL_TOOL_NAME,
    TOOL_SEARCH_DESCRIPTION,
    TOOL_SEARCH_NAME,
    TOOLS_ON_DEMAND_PROMPT,
    ToolsOnDemandMiddleware,
)

from ._scripted_chat import ScriptedChatModel, StreamingScriptedChatModel, answer

_PROVIDER = "anthropic"
_BOUND = 10
_PROMPT = (
    "The tools below are listed by name and one line only. Before you call one, load it: call `tool_search` "
    "with a few words, or with the tool's name; it returns the name, a one-line description and the arguments of "
    "each tool it finds. Call a loaded tool with `call_tool`, giving its name and its arguments as its definition "
    "says, the arguments as a JSON object written as text."
)
_LOOP_TOOLS = [TOOL_SEARCH_NAME, CALL_TOOL_NAME]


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


def _request(tools: list[BaseTool | dict[str, Any]], messages: Sequence[AnyMessage] = ()) -> ModelRequest:
    return ModelRequest(model=object(), messages=list(messages), tools=tools, state={"messages": []})  # type: ignore[arg-type]


async def _step(
    middleware: ToolsOnDemandMiddleware, request: ModelRequest, reply: AIMessage | None = None
) -> tuple[ModelRequest, ModelResponse]:
    """The request the middleware passes on, and its response to the model's ``reply``."""
    seen: list[ModelRequest] = []

    async def handler(passed: ModelRequest) -> ModelResponse:
        seen.append(passed)
        return ModelResponse(result=[reply or AIMessage(content="ok")], structured_response="kept")

    response = await middleware.awrap_model_call(request, handler)
    return seen[0], response


async def _carried(middleware: ToolsOnDemandMiddleware, request: ModelRequest) -> list[BaseTool | dict[str, Any]]:
    return (await _step(middleware, request))[0].tools


def _names(tools: Sequence[BaseTool | dict[str, Any]]) -> list[str]:
    return [tool.name if isinstance(tool, BaseTool) else tool["name"] for tool in tools]


async def _search(middleware: ToolsOnDemandMiddleware, **args: Any) -> ToolMessage:
    tool = middleware.tools[0]
    return await tool.ainvoke({"type": "tool_call", "name": TOOL_SEARCH_NAME, "args": args, "id": "s1"})


def _found(*names: str) -> list[dict[str, Any]]:
    """What ``tool_search`` answers for the reach's tools ``names``."""
    return [
        {"name": name, "description": f"Reads the {name} records in full.", "input_schema": _schema(name)}
        for name in names
    ]


def _call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _wire_call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    """A call of the reach tool ``name`` as the model writes it."""
    return _call(CALL_TOOL_NAME, {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}, call_id)


async def _loop(
    model: ScriptedChatModel,
    reach: _FakeReach,
    call: _RecordingCall,
    thread: LoopThread | None = None,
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
    reach = _FakeReach(1200)
    model = ScriptedChatModel(script=[answer("hello")])
    loop = await _loop(model, reach, _RecordingCall())

    state = await loop.run([HumanMessage("hi")])

    assert state["messages"][-1].content == "hello"
    system = model.sent[0][0]
    assert count_tokens_approximately([system]) > trimming_middleware_settings().max_tokens
    assert "- tool_1199: Reads the tool_1199 records." in system.text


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


async def test_a_request_carries_the_loops_two_tools_and_no_handle_and_other_tools_stay() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)
    other = StructuredTool(name="other_tool", description="Another middleware's tool.", args_schema={"type": "object"})
    provider_tool = {"type": "web_search", "name": "web_search"}

    carried = await _carried(middleware, _request([*middleware.tools, other, *_handles(reach), provider_tool]))

    assert _names(carried) == [*_LOOP_TOOLS, "other_tool", "web_search"]
    assert reach.describes == []


async def test_the_requests_tools_are_the_same_bytes_before_and_after_a_load() -> None:
    carried: list[str] = []

    class _Recording(ScriptedChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:  # type: ignore[override]
            carried.append(json.dumps([convert_to_openai_tool(tool) for tool in tools]))
            return super().bind_tools(tools, **kwargs)

    model = _Recording(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]),
            answer(tool_calls=[_wire_call("tool_007", {"tool_007_arg": "x"}, "c1")]),
            answer("done"),
        ]
    )
    loop = await _loop(model, _FakeReach(), _RecordingCall())

    await loop.run([HumanMessage("use tool 7")])

    assert len(carried) == 3
    assert carried[0] == carried[1] == carried[2]
    first, second, third = ([message.model_dump_json() for message in sent] for sent in model.sent)
    assert second[: len(first)] == first
    assert third[: len(second)] == second


# --- the wire form of a reach tool's call --------------------------------------------------------


async def test_a_request_carries_the_histories_reach_calls_as_call_tool_and_leaves_the_history() -> None:
    middleware = await _middleware(_FakeReach())
    history: list[AnyMessage] = [
        HumanMessage("use tool 7"),
        AIMessage(
            content="Looking.",
            tool_calls=[_call("tool_007", {"tool_007_arg": "é"}, "c1"), _call("other_tool", {"a": 1}, "c2")],
        ),
        ToolMessage("done", tool_call_id="c1", name="tool_007", id="r1"),
        ToolMessage("other", tool_call_id="c2", name="other_tool"),
        AIMessage(content="It is done."),
    ]
    before = [message.model_copy(deep=True) for message in history]

    passed, _ = await _step(middleware, _request([], history))

    sent = passed.messages[1]
    assert isinstance(sent, AIMessage)
    assert sent.tool_calls == [_wire_call("tool_007", {"tool_007_arg": "é"}, "c1"), _call("other_tool", {"a": 1}, "c2")]
    assert sent.content == "Looking."
    assert passed.messages[2] == ToolMessage("done", tool_call_id="c1", name=CALL_TOOL_NAME, id="r1")
    assert [passed.messages[n] is history[n] for n in (0, 3, 4)] == [True, True, True]
    assert history == before


async def test_an_answers_call_tool_calls_become_calls_of_the_named_tools_under_the_same_ids() -> None:
    middleware = await _middleware(_FakeReach())
    # Some adapters write the wire from the answer's own blocks, so they stay in the form the model wrote.
    content: list[str | dict[Any, Any]] = [
        {"type": "tool_use", "id": "c1", "name": CALL_TOOL_NAME, "input": {"name": "tool_007", "arguments": "{}"}}
    ]
    reply = AIMessage(
        content=content,
        id="m1",
        tool_calls=[
            _wire_call("tool_007", {}, "c1"),
            _call(TOOL_SEARCH_NAME, {"query": "x"}, "s1"),
            _wire_call("tool_008", {"tool_008_arg": "y"}, "c2"),
        ],
        usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    )

    _, response = await _step(middleware, _request([]), reply)

    (named,) = response.result
    assert isinstance(named, AIMessage)
    assert named.tool_calls == [
        _call("tool_007", {}, "c1"),
        _call(TOOL_SEARCH_NAME, {"query": "x"}, "s1"),
        _call("tool_008", {"tool_008_arg": "y"}, "c2"),
    ]
    assert (named.id, named.content, named.usage_metadata) == ("m1", content, reply.usage_metadata)
    assert response.structured_response == "kept"


@pytest.mark.parametrize(
    "args",
    [
        {"name": "gone", "arguments": "{}"},
        {"name": "tool_007", "arguments": "x"},
        {"name": "tool_007", "arguments": {}},
        {"name": "tool_007"},
        {"name": ["tool_007"], "arguments": "{}"},
        {},
    ],
)
async def test_a_call_tool_call_that_names_no_reach_call_stays_as_it_came(args: dict[str, Any]) -> None:
    middleware = await _middleware(_FakeReach())
    reply = AIMessage(content="", tool_calls=[_call(CALL_TOOL_NAME, args, "c1")])

    _, response = await _step(middleware, _request([]), reply)
    passed, _ = await _step(middleware, _request([], [reply]))

    assert response.result == [reply]
    assert passed.messages == [reply]


async def test_tool_search_is_bound_with_its_description_and_arguments() -> None:
    middleware = await _middleware(_FakeReach())

    function = convert_to_openai_tool(middleware.tools[0])["function"]

    assert TOOL_SEARCH_DESCRIPTION == (
        "Find tools by what they do, or by name. Returns up to max_results tools, each with its name, a one-line "
        "description and its arguments, so you can call them with call_tool from your next step."
    )
    assert (function["name"], function["description"]) == (TOOL_SEARCH_NAME, TOOL_SEARCH_DESCRIPTION)
    assert set(function["parameters"]["properties"]) == {"query", "max_results"}
    assert function["parameters"]["required"] == ["query"]


async def test_call_tool_is_bound_with_its_description_and_a_text_of_arguments_strict_or_not() -> None:
    middleware = await _middleware(_FakeReach())

    function = convert_to_openai_tool(middleware.tools[1])["function"]
    strict = convert_to_openai_tool(middleware.tools[1], strict=True)["function"]

    assert CALL_TOOL_DESCRIPTION == (
        "Call a tool by its name with its arguments, as the definition tool_search returned gives them: a JSON object, "
        "written as text."
    )
    assert (function["name"], function["description"]) == (CALL_TOOL_NAME, CALL_TOOL_DESCRIPTION)
    assert function["parameters"] == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "arguments": {"type": "string", "description": "The tool's arguments: a JSON object, written as text."},
        },
        "required": ["name", "arguments"],
    }
    assert strict["parameters"] == {**function["parameters"], "additionalProperties": False}


class _GoogleStoppedBeforeTheNetwork(ChatGoogleGenerativeAI):
    """The Google adapter, answering a ``Totals`` call in the server's place; keeps each request's own form."""

    _requests: list[Any] = PrivateAttr(default_factory=list)

    async def _agenerate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        kwargs.pop("stream", None)
        self._requests.append(self._prepare_request(messages, stop=stop, **kwargs)["config"])
        done = _call("Totals", {"by_day": {"monday": 1}}, "a1")
        return ChatResult(generations=[ChatGeneration(message=answer(tool_calls=[done]))])


async def test_a_forced_google_call_declares_a_place_for_a_found_tools_arguments() -> None:
    totals = {
        "title": "Totals",
        "type": "object",
        "properties": {"by_day": {"type": "object", "additionalProperties": {"type": "number"}}},
        "required": ["by_day"],
    }
    model = _GoogleStoppedBeforeTheNetwork(model="gemini-2.5-flash-lite", api_key=SecretStr("x"))
    reach = _FakeReach(3)
    loop = await build_model_loop(
        model,
        "google",
        tools=_handles(reach),
        instructions="Be brief.",
        max_steps=5,
        rail=structured_output_rail(model, "google", totals),
        tools_on_demand=await _middleware(reach),
    )

    await loop.run([HumanMessage("count")])

    (config,) = model._requests
    assert config.tool_config.function_calling_config.mode.value == "ANY"
    (call_tool,) = [f for t in config.tools for f in t.function_declarations if f.name == CALL_TOOL_NAME]
    assert str(call_tool.parameters.properties["arguments"].type) == "Type.STRING"
    assert call_tool.parameters.required == ["name", "arguments"]


# --- tool_search ---------------------------------------------------------------------------------


async def test_tool_search_answers_the_definition_of_each_found_tool() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    message = await _search(middleware, query="tool_00", max_results=3)

    assert reach.searches == [("tool_00", 3)]
    assert (message.tool_call_id, message.name) == ("s1", TOOL_SEARCH_NAME)
    assert json.loads(message.text) == _found("tool_000", "tool_001", "tool_002")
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

    assert str(raised.value) == "max_results is above the bound (10)"
    assert reach.searches == []


async def test_tool_search_refuses_an_empty_query() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    with pytest.raises(ToolException) as raised:
        await _search(middleware, query="")

    assert str(raised.value) == "query is empty"
    assert reach.searches == []


async def test_a_tool_searched_again_is_answered_again_from_the_one_read_of_its_definition() -> None:
    reach = _FakeReach()
    middleware = await _middleware(reach)

    first = await _search(middleware, query="tool_007")
    second = await _search(middleware, query="tool_007")

    assert first.content == second.content
    assert reach.describes == ["tool_007"]


async def test_tool_search_answers_only_the_tools_the_reach_listed() -> None:
    reach = _ReachSearchingWider()
    middleware = await _middleware(reach)

    message = await _search(middleware, query="tool_007")

    assert json.loads(message.text) == _found("tool_007")
    assert reach.describes == ["tool_007"]


# --- the clash -----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", _LOOP_TOOLS)
async def test_a_reach_tool_named_as_a_tool_of_the_loop_is_the_clash(name: str) -> None:
    reach = _FakeReach(names=["tool_001", name])

    with pytest.raises(DuplicateToolNameError) as raised:
        await _middleware(reach)
    with pytest.raises(DuplicateToolNameError) as checked:
        check_unique_tool_names([*(entry.name for entry in reach.entries), *_LOOP_TOOLS])

    assert str(raised.value) == str(checked.value) == f"duplicate tool name {name}"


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


async def test_a_found_tool_is_called_through_call_tool_and_stored_under_its_own_name() -> None:
    call = _RecordingCall()
    model = ScriptedChatModel(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]),
            answer(tool_calls=[_wire_call("tool_007", {"tool_007_arg": "x"}, "c1")]),
            answer("done"),
        ]
    )
    loop = await _loop(model, _FakeReach(), call)

    state = await loop.run([HumanMessage("use tool 7")])

    assert [bind["tools"] for bind in model.binds] == [_LOOP_TOOLS] * 3
    assert call.calls == [("tool_007", {"tool_007_arg": "x"})]
    _, _, searched, called, result, last = state["messages"]
    assert json.loads(searched.text) == _found("tool_007")
    assert called.tool_calls == [_call("tool_007", {"tool_007_arg": "x"}, "c1")]
    assert (result.name, result.tool_call_id, result.content) == ("tool_007", "c1", "done")
    assert last.content == "done"
    (sent,) = [message for message in model.sent[2] if isinstance(message, AIMessage) and message.tool_calls][1:]
    assert sent.tool_calls == [_wire_call("tool_007", {"tool_007_arg": "x"}, "c1")]


@pytest.mark.parametrize("arguments", ["tool_007_arg=x", '["x"]', "null", "", {"tool_007_arg": "x"}])
async def test_text_that_holds_no_object_of_arguments_is_the_tools_error(arguments: Any) -> None:
    call = _RecordingCall()
    wire = _call(CALL_TOOL_NAME, {"name": "tool_007", "arguments": arguments}, "c1")
    model = ScriptedChatModel(script=[answer(tool_calls=[wire]), answer("went on")])
    loop = await _loop(model, _FakeReach(), call)

    state = await loop.run([HumanMessage("call it")])

    (result,) = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert (result.content, result.status) == (
        "call_tool takes the name of a listed tool and its arguments as a JSON object, written as text",
        "error",
    )
    assert call.calls == []
    assert state["messages"][-1].content == "went on"


async def test_a_reach_tool_kept_from_the_clearing_by_name_keeps_its_result(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "CONTEXT_OVERFLOW_METHODS": '["context_editing"]',
        "CONTEXT_EDITING_TRIGGER_TOKENS": "1",
        "CONTEXT_EDITING_KEEP_TOOL_RESULTS": "0",
        "CONTEXT_EDITING_EXCLUDE_TOOLS": '["tool_007"]',
    }.items():
        monkeypatch.setenv(name, value)
    caches = (context_overflow_settings, context_editing_settings)
    for cached in caches:
        cached.cache_clear()
    try:
        calls = [_wire_call("tool_007", {}, "c1"), _wire_call("tool_008", {}, "c2")]
        model = ScriptedChatModel(script=[answer(tool_calls=calls), answer("done")])
        await (await _loop(model, _FakeReach(), _RecordingCall())).run([HumanMessage("use both")])
    finally:
        for cached in caches:
            cached.cache_clear()

    results = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert [(result.name, result.content) for result in results] == [
        (CALL_TOOL_NAME, "done"),
        (CALL_TOOL_NAME, "[cleared]"),
    ]


async def test_the_streamed_events_name_the_tool_called_and_never_call_tool() -> None:
    model = StreamingScriptedChatModel(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]),
            answer("Calling it.", tool_calls=[_wire_call("tool_007", {"tool_007_arg": "x"}, "c1")]),
            answer("All done."),
        ]
    )
    loop = await _loop(model, _FakeReach(), _RecordingCall())

    events = [event async for event in loop.stream([HumanMessage("use tool 7")])]

    assert [(event.name, event.data["name"]) for event in events if event.name in ("tool.call", "tool.result")] == [
        ("tool.call", TOOL_SEARCH_NAME),
        ("tool.result", TOOL_SEARCH_NAME),
        ("tool.call", "tool_007"),
        ("tool.result", "tool_007"),
    ]
    (called,) = [event for event in events if event.name == "tool.call" and event.data["name"] == "tool_007"]
    assert called.data == {"call_id": "c1", "name": "tool_007", "arguments": {"tool_007_arg": "x"}}
    assert "".join(event.data["text"] for event in events if event.name == "message.delta") == "Calling it.All done."
    assert not [event for event in events if CALL_TOOL_NAME in json.dumps(event.data)]


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"name": "gone", "arguments": "{}"}, "gone is not in the reach"),
        (
            {"arguments": "{}"},
            "call_tool takes the name of a listed tool and its arguments as a JSON object, written as text",
        ),
    ],
)
async def test_a_call_tool_call_that_names_no_reach_call_is_the_tools_error_and_the_loop_goes_on(
    args: dict[str, Any], error: str
) -> None:
    class _Refusing(_FakeReach):
        async def describe(self, name: str) -> BridgeToolDefinition:
            if name not in {entry.name for entry in self.entries}:
                raise RuntimeRefused(f"{name} is not in the reach")
            return await super().describe(name)

    call = _RecordingCall()
    model = ScriptedChatModel(script=[answer(tool_calls=[_call(CALL_TOOL_NAME, args, "c1")]), answer("went on")])
    loop = await _loop(model, _Refusing(), call)

    state = await loop.run([HumanMessage("call it")])

    results = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert [(result.content, result.status) for result in results] == [(error, "error")]
    assert call.calls == []
    assert state["messages"][-1].content == "went on"


async def test_a_tool_the_reach_describes_but_does_not_list_is_not_called() -> None:
    model = ScriptedChatModel(script=[answer(tool_calls=[_wire_call("outside", {}, "c1")]), answer("went on")])
    loop = await _loop(model, _ReachSearchingWider(), _RecordingCall())

    await loop.run([HumanMessage("call it")])

    (result,) = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert result.content == (
        "call_tool takes the name of a listed tool and its arguments as a JSON object, written as text"
    )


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
        ("max_results is above the bound (10)", "error"),
        ("query is empty", "error"),
    ]


async def test_a_thread_goes_on_from_its_searches_with_the_same_tools() -> None:
    saver = InMemorySaver()
    first = ScriptedChatModel(
        script=[answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_007"}, "s1")]), answer("found")]
    )
    await (await _loop(first, _FakeReach(), _RecordingCall(), LoopThread(saver, "t-1"))).run([HumanMessage("find")])
    second = ScriptedChatModel(script=[answer(tool_calls=[_wire_call("tool_007", {}, "c1")]), answer("again")])
    call = _RecordingCall()

    await (await _loop(second, _FakeReach(), call, LoopThread(saver, "t-1"))).run([HumanMessage("again")])

    assert [bind["tools"] for bind in (*first.binds, *second.binds)] == [_LOOP_TOOLS] * 4
    assert _found("tool_007") in [json.loads(m.text) for m in second.sent[0] if isinstance(m, ToolMessage)]
    assert call.calls == [("tool_007", {})]


class _LoadedNamesState(AgentState[Any]):
    loaded_tools: NotRequired[Annotated[list[str], PrivateStateAttr]]


class _KeepsLoadedNames(AgentMiddleware[_LoadedNamesState, Any, Any]):
    """Stores a ``loaded_tools`` key no loop of tools on demand reads."""

    state_schema = _LoadedNamesState

    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any]:
        return {"loaded_tools": ["tool_007"]}


async def test_a_thread_that_holds_a_key_the_loop_does_not_know_goes_on() -> None:
    saver = InMemorySaver()
    thread = LoopThread(saver, "t-1")
    stored = await build_model_loop(
        ScriptedChatModel(script=[answer("stored")]),
        _PROVIDER,
        tools=[],
        instructions="Be brief.",
        max_steps=5,
        thread=thread,
        middlewares=[_KeepsLoadedNames()],
    )
    await stored.run([HumanMessage("first")])
    values = (await stored.graph.aget_state({"configurable": {"thread_id": "t-1"}})).values
    assert values["loaded_tools"] == ["tool_007"]
    model = ScriptedChatModel(script=[answer("went on")])

    state = await (await _loop(model, _FakeReach(), _RecordingCall(), thread)).run([HumanMessage("second")])

    assert [message.text for message in state["messages"]] == ["first", "stored", "second", "went on"]
    assert model.binds[0]["tools"] == _LOOP_TOOLS


async def test_a_run_paused_inside_a_tool_resumes_after_another_tool_left_the_reach() -> None:
    async def asks(name: str, arguments: dict[str, Any]) -> Any:
        return interrupt("which one?")

    def handles(reach: _FakeReach) -> list[StructuredTool]:
        return [platform_tool_handle(entry.name, entry.description, asks) for entry in reach.entries]

    async def loop_over(model: ScriptedChatModel, reach: _FakeReach) -> ModelLoop:
        return await build_model_loop(
            model,
            _PROVIDER,
            tools=handles(reach),
            instructions="Be brief.",
            max_steps=5,
            thread=LoopThread(saver, "t-1"),
            tools_on_demand=await _middleware(reach),
        )

    saver = InMemorySaver()
    first = ScriptedChatModel(
        script=[
            answer(tool_calls=[_call(TOOL_SEARCH_NAME, {"query": "tool_00"}, "s1")]),
            answer(tool_calls=[_wire_call("tool_001", {}, "c1")]),
        ]
    )
    await (await loop_over(first, _FakeReach(3))).run([HumanMessage("ask")])
    second = ScriptedChatModel(script=[answer("thanks")])
    narrower = _FakeReach(names=["tool_000", "tool_001"])

    state = await (await loop_over(second, narrower)).run(resume="the first")

    assert state["messages"][-1].content == "thanks"
    assert second.binds[0]["tools"] == _LOOP_TOOLS
