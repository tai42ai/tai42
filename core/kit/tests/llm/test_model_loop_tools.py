"""The tools of a model loop as the provider gets them: every one with its definition, in every request alike."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Annotated, Any, NotRequired

import httpx
import pytest
from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import interrupt
from tai42_contract.presets import PresetSpec

from tai42_kit.llm.loop import LoopThread, build_model_loop
from tai42_kit.llm.models import get_llm
from tai42_kit.llm.platform_tools import platform_tool_handle, preset_arguments_schema, preset_tool_handle
from tai42_kit.llm.settings import context_editing_settings, context_overflow_settings
from tai42_kit.llm.structured_rail import structured_output_rail

from ._provider_stub import VENDOR_IMPORT_WARNINGS, ProviderStub, build_against
from ._scripted_chat import ScriptedChatModel, StreamingScriptedChatModel, answer

pytestmark = VENDOR_IMPORT_WARNINGS

_INSTRUCTIONS = '  Be brief.\n\n- Never guess: é, "quotes".\n'
_PLACE = {
    "title": "Place",
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}

_NONE: dict[str, Any] = {"type": "object", "properties": {}}
_NESTED = {
    "type": "object",
    "properties": {
        "window": {
            "type": "object",
            "properties": {"from": {"type": "string", "format": "date"}, "days": {"type": "integer", "minimum": 1}},
            "required": ["from"],
        },
        "note": {"type": "string", "description": "Free text."},
    },
    "required": ["window"],
}
_CHOICE = {
    "type": "object",
    "properties": {
        "level": {"enum": ["low", "high"]},
        "target": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
    },
    "required": ["level"],
}
_SCHEMAS = [
    pytest.param(_NONE, id="no-arguments"),
    pytest.param(_NESTED, id="nested-object"),
    pytest.param(_CHOICE, id="choice"),
]


async def _done(name: str, arguments: dict[str, Any]) -> Any:
    return f"{name} done"


def _word_schema(index: int) -> dict[str, Any]:
    return {"type": "object", "properties": {f"word_{index}": {"type": "string"}}, "required": [f"word_{index}"]}


def _handles(names: Sequence[str]) -> list[StructuredTool]:
    return [
        platform_tool_handle(name, f"The {name} tool.\nIts second line.", _done, _word_schema(index))
        for index, name in enumerate(names)
    ]


def _call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


class _Provider:
    """An OpenAI-shaped server answering each request with the next of ``answers``; keeps each request's body."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.bodies: list[dict[str, Any]] = []
        self._answers = list(answers)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        message = {"role": "assistant", "content": None, **self._answers[len(self.bodies) - 1]}
        choice = {"index": 0, "message": message, "finish_reason": "stop"}
        usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
        body = {"id": "r", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice], "usage": usage}
        return httpx.Response(200, json=body)

    def model(self) -> BaseChatModel:
        """The provider's chat model, declaring native structured output, over this server."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        llm = get_llm("openai", model="m", api_key="k", http_async_client=client)
        return llm.model_copy(update={"profile": {"structured_output": True}})


def _calls(name: str, arguments: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    """An answer of :class:`_Provider` that calls ``name``."""
    function = {"name": name, "arguments": json.dumps(arguments)}
    return {"tool_calls": [{"id": call_id, "type": "function", "function": function}]}


def _wire_tool(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}


@pytest.mark.parametrize("count", [5, 500])
async def test_every_request_carries_every_tool_with_its_definition_and_the_instructions_alone(count: int) -> None:
    names = [f"tool_{index:03}" for index in range(count)]
    provider = _Provider(_calls("tool_004", {"word_4": "x"}), {"content": "all done"})
    loop = await build_model_loop(
        provider.model(), "openai", tools=_handles(names), instructions=_INSTRUCTIONS, max_steps=5
    )

    state = await loop.run([HumanMessage("use tool 4")])

    assert state["messages"][-1].content == "all done"
    first, second = provider.bodies
    assert first["tools"] == [
        _wire_tool(name, f"The {name} tool.\nIts second line.", _word_schema(index)) for index, name in enumerate(names)
    ]
    assert json.dumps(first["tools"]) == json.dumps(second["tools"])
    assert first["messages"] == [
        {"role": "system", "content": _INSTRUCTIONS},
        {"role": "user", "content": "use tool 4"},
    ]
    assert second["messages"][:2] == first["messages"]
    assert (second["messages"][-1]["role"], second["messages"][-1]["content"]) == ("tool", "tool_004 done")


@pytest.mark.parametrize("schema", _SCHEMAS)
@pytest.mark.parametrize("with_answer_schema", [False, True])
async def test_a_tools_schema_reaches_the_provider_as_its_own(schema: dict[str, Any], with_answer_schema: bool) -> None:
    provider = _Provider(_calls("Place", {"city": "here"}) if with_answer_schema else {"content": "done"})
    model = provider.model()
    rail = structured_output_rail(model, "openai", _PLACE, binds_tools=True) if with_answer_schema else None
    tools = [platform_tool_handle("lookup", "Look up.", _done, schema)]
    loop = await build_model_loop(model, "openai", tools=tools, instructions="Be brief.", max_steps=5, rail=rail)

    await loop.run([HumanMessage("hi")])

    assert provider.bodies[0]["tools"][0] == _wire_tool("lookup", "Look up.", schema)


@pytest.mark.parametrize("schema", _SCHEMAS)
@pytest.mark.parametrize(
    ("provider", "settings", "where"),
    [
        pytest.param("openai", {}, ("function", "parameters"), id="openai"),
        pytest.param("openai", {"use_responses_api": True}, ("parameters",), id="openai-responses"),
        pytest.param("xai", {}, ("function", "parameters"), id="xai"),
        pytest.param("anthropic", {}, ("input_schema",), id="anthropic"),
        pytest.param("mistral", {}, ("function", "parameters"), id="mistral"),
    ],
)
@pytest.mark.usefixtures("mistral_token_count_by_length")
async def test_a_tools_schema_reaches_the_providers_api_as_declared(
    stub: ProviderStub, provider: str, settings: dict[str, Any], where: tuple[str, ...], schema: dict[str, Any]
) -> None:
    tools = [platform_tool_handle("lookup", "Look up.", _done, schema)]
    model = build_against(provider, stub, **settings)
    loop = await build_model_loop(model, provider, tools=tools, instructions="Be brief.", max_steps=5)

    await loop.run([HumanMessage("hi")])

    (request,) = stub.requests
    (sent,) = request.body["tools"]
    for key in where:
        sent = sent[key]
    assert sent == schema


async def test_a_preset_reaches_the_provider_without_its_fixed_arguments() -> None:
    provider = _Provider({"content": "done"})
    preset = PresetSpec(name="week", description="A week.", base_tool="lookup", fixed_kwargs={"note": "fixed"})
    tools = [preset_tool_handle(preset, _done, preset_arguments_schema(preset, _NESTED))]
    loop = await build_model_loop(provider.model(), "openai", tools=tools, instructions="", max_steps=5)

    await loop.run([HumanMessage("hi")])

    sent = {"type": "object", "properties": {"window": _NESTED["properties"]["window"]}, "required": ["window"]}
    assert provider.bodies[0]["tools"] == [_wire_tool("week", "A week.", sent)]


async def test_a_structured_answer_beside_tools_is_given_through_a_tool_and_makes_none_strict() -> None:
    provider = _Provider(_calls("lookup", {"level": "low"}), _calls("Place", {"city": "here"}, "c2"))
    model = provider.model()
    loop = await build_model_loop(
        model,
        "openai",
        tools=[platform_tool_handle("lookup", "Look up.", _done, _CHOICE)],
        instructions="Be brief.",
        max_steps=5,
        rail=structured_output_rail(model, "openai", _PLACE, binds_tools=True),
    )

    state = await loop.run([HumanMessage("where")])

    assert state["structured_response"] == {"city": "here"}
    for body in provider.bodies:
        assert "response_format" not in body
        assert body["tool_choice"] == "required"
        assert [tool["function"]["name"] for tool in body["tools"]] == ["lookup", "Place"]
        assert not [tool for tool in body["tools"] if tool["function"].get("strict")]


async def test_a_structured_answer_without_tools_is_the_providers_own() -> None:
    provider = _Provider({"content": '{"city": "here"}'})
    model = provider.model()
    rail = structured_output_rail(model, "openai", _PLACE, binds_tools=False)
    loop = await build_model_loop(model, "openai", tools=[], instructions="Be brief.", max_steps=5, rail=rail)

    state = await loop.run([HumanMessage("where")])

    assert state["structured_response"] == {"city": "here"}
    (body,) = provider.bodies
    assert body["response_format"]["json_schema"]["name"] == "Place"
    assert not body.get("tools")
    assert "tool_choice" not in body


#: What a thread may hold of two tools the loop does not bind: a search, and a call that was refused.
_UNBOUND_CALLS: list[BaseMessage] = [
    HumanMessage("find"),
    answer(tool_calls=[_call("tool_search", {"query": "tool"}, "s1")]),
    ToolMessage(content='[{"name": "tool_000"}]', tool_call_id="s1", name="tool_search"),
    answer(tool_calls=[_call("call_tool", {"name": "tool_009", "arguments": "{}"}, "s2")]),
    ToolMessage(content="no such tool", tool_call_id="s2", name="call_tool", status="error"),
    answer("found"),
]


async def test_a_thread_that_holds_calls_of_tools_the_loop_does_not_bind_goes_on_and_sends_them_as_stored() -> None:
    provider = _Provider(_calls("tool_000", {"word_0": "x"}), {"content": "went on"})
    thread = LoopThread(InMemorySaver(), "t-1")
    loop = await build_model_loop(
        provider.model(), "openai", tools=_handles(["tool_000"]), instructions="Be brief.", max_steps=5, thread=thread
    )
    await loop.write(_UNBOUND_CALLS)

    state = await loop.run([HumanMessage("again")])

    assert state["messages"][-1].content == "went on"
    sent = provider.bodies[0]["messages"]
    assert [call["function"] for message in sent for call in message.get("tool_calls") or []] == [
        {"name": "tool_search", "arguments": '{"query": "tool"}'},
        {"name": "call_tool", "arguments": '{"name": "tool_009", "arguments": "{}"}'},
    ]
    assert [message["content"] for message in sent if message["role"] == "tool"] == [
        '[{"name": "tool_000"}]',
        "no such tool",
    ]
    assert [tool["function"]["name"] for tool in provider.bodies[0]["tools"]] == ["tool_000"]


@pytest.mark.parametrize("name", ["tool_search", "call_tool"])
async def test_a_call_copied_from_the_thread_of_a_tool_the_loop_does_not_bind_is_answered_and_the_run_goes_on(
    name: str,
) -> None:
    provider = _Provider(_calls(name, {"name": "tool_000", "arguments": "{}"}), {"content": "went on"})
    thread = LoopThread(InMemorySaver(), "t-1")
    loop = await build_model_loop(
        provider.model(), "openai", tools=_handles(["tool_000"]), instructions="Be brief.", max_steps=5, thread=thread
    )
    await loop.write(_UNBOUND_CALLS)

    state = await loop.run([HumanMessage("again")])

    assert state["messages"][-1].content == "went on"
    answered = provider.bodies[1]["messages"][-1]
    assert (answered["role"], answered["content"]) == (
        "tool",
        f"Error: {name} is not a valid tool, try one of [tool_000].",
    )


async def test_a_run_paused_inside_a_tool_resumes_over_calls_and_tools_the_loop_binds_no_more() -> None:
    async def asks(name: str, arguments: dict[str, Any]) -> Any:
        return interrupt("which one?")

    async def loop_over(model: ScriptedChatModel, names: Sequence[str]) -> Any:
        tools = [platform_tool_handle(name, "Asks.", asks, _NONE) for name in names]
        thread = LoopThread(saver, "t-1")
        return await build_model_loop(
            model, "anthropic", tools=tools, instructions="Be brief.", max_steps=5, thread=thread
        )

    saver = InMemorySaver()
    first = ScriptedChatModel(script=[answer(tool_calls=[_call("asking", {}, "c1")])])
    await (await loop_over(first, ["asking", "left"])).run([*_UNBOUND_CALLS, HumanMessage("ask")])
    second = ScriptedChatModel(script=[answer("thanks")])

    state = await (await loop_over(second, ["asking"])).run(resume="the first")

    assert state["messages"][-1].content == "thanks"
    assert [m.text for m in second.sent[0] if isinstance(m, ToolMessage)][-1] == "the first"
    assert second.binds[0]["tools"] == ["asking"]


@pytest.mark.parametrize("name", ["tool_search", "call_tool"])
async def test_a_tool_of_any_name_is_called_as_any_other(name: str) -> None:
    called: list[tuple[str, dict[str, Any]]] = []

    async def record(tool: str, arguments: dict[str, Any]) -> str:
        called.append((tool, arguments))
        return "found"

    model = StreamingScriptedChatModel(script=[answer(tool_calls=[_call(name, {"query": "x"}, "c1")]), answer("done")])
    tools = [platform_tool_handle(name, "An ordinary tool.", record, _NONE)]
    loop = await build_model_loop(model, "anthropic", tools=tools, instructions="Be brief.", max_steps=5)

    events = [event async for event in loop.stream([HumanMessage("go")])]

    assert called == [(name, {"query": "x"})]
    assert [(event.name, event.data["name"]) for event in events if event.name in ("tool.call", "tool.result")] == [
        ("tool.call", name),
        ("tool.result", name),
    ]


async def test_a_tool_kept_from_the_clearing_by_name_keeps_its_result(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "CONTEXT_OVERFLOW_METHODS": '["context_editing"]',
        "CONTEXT_EDITING_TRIGGER_TOKENS": "1",
        "CONTEXT_EDITING_KEEP_TOOL_RESULTS": "0",
        "CONTEXT_EDITING_EXCLUDE_TOOLS": '["kept"]',
    }.items():
        monkeypatch.setenv(name, value)
    caches = (context_overflow_settings, context_editing_settings)
    for cached in caches:
        cached.cache_clear()
    try:
        calls = [_call("kept", {}, "c1"), _call("cleared", {}, "c2")]
        model = ScriptedChatModel(script=[answer(tool_calls=calls), answer("done")])
        loop = await build_model_loop(
            model, "anthropic", tools=_handles(["kept", "cleared"]), instructions="Be brief.", max_steps=5
        )
        await loop.run([HumanMessage("use both")])
    finally:
        for cached in caches:
            cached.cache_clear()

    results = [message for message in model.sent[1] if isinstance(message, ToolMessage)]
    assert [(result.name, result.content) for result in results] == [("kept", "kept done"), ("cleared", "[cleared]")]


class _LoadedNamesState(AgentState[Any]):
    loaded_tools: NotRequired[Annotated[list[str], PrivateStateAttr]]


class _KeepsLoadedNames(AgentMiddleware[_LoadedNamesState, Any, Any]):
    """Stores a ``loaded_tools`` key no loop reads."""

    state_schema = _LoadedNamesState

    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any]:
        return {"loaded_tools": ["lookup"]}


async def test_a_thread_that_holds_a_key_the_loop_does_not_know_goes_on() -> None:
    thread = LoopThread(InMemorySaver(), "t-1")
    texts = []
    for middlewares, reply in (([_KeepsLoadedNames()], "stored"), ([], "went on")):
        model = ScriptedChatModel(script=[AIMessage(content=reply, usage_metadata=answer().usage_metadata)])
        loop = await build_model_loop(
            model,
            "anthropic",
            tools=_handles(["lookup"]),
            instructions="Be brief.",
            max_steps=5,
            thread=thread,
            middlewares=middlewares,
        )
        texts = [message.text for message in (await loop.run([HumanMessage("hi")]))["messages"]]

    assert texts == ["hi", "stored", "hi", "went on"]
