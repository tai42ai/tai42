"""The model loop over a scripted model and the adapter's handles: one run, its thread, its stack, its events."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.utilities.types import Audio, Image
from langchain.agents.middleware import AgentMiddleware, ContextEditingMiddleware
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.model_profile import ModelProfile
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from mcp.types import ResourceLink, TextContent
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import AnyUrl
from tai42_contract.app import tai42_app
from tai42_contract.monitoring import SpanKind, StepRole, TraceContext
from tai42_contract.tools import ClientToolError

from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.llm import loop as loop_module
from tai42_kit.llm.loop import INTERRUPTED_TOOL_RESULT, LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.middleware.rolling_cache_mark import RollingCacheMarkMiddleware
from tai42_kit.llm.middleware.trimming import TrimmingBudgetTooSmallError
from tai42_kit.llm.model_requests import CutOffToolCallError
from tai42_kit.llm.platform_tools import UncarriedMediaResultError, platform_tool_handle
from tai42_kit.llm.settings import (
    ContextOverflowEffective,
    ContextOverflowOwn,
    context_editing_settings,
    context_overflow_settings,
    summarization_middleware_settings,
    trimming_middleware_settings,
)
from tai42_kit.llm.stream_projection import MODEL_NODE, TOOLS_NODE, LoopEvent
from tai42_kit.llm.structured_rail import CutOffStructuredAnswerError, structured_output_rail
from tai42_kit.llm.thread_write import write_thread_messages
from tai42_kit.llm.usage import UsageFiguresMissingError
from tai42_kit.monitoring.otel import OtelWriter
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import poll_until

from ._scripted_chat import ScriptedChatModel, StreamingScriptedChatModel, answer
from .conftest import finished_observations

_PROVIDER = "anthropic"
_TOOL_TIER: ModelProfile = {}
_SCHEMA = {
    "title": "Answer",
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}


class _RecordingCall:
    """The caller-given call: answers each tool call from ``results`` by name, keeping each ``(name, arguments)``."""

    def __init__(self, **results: Any) -> None:
        self.results = results
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        result = self.results[name]
        if isinstance(result, Exception):
            raise result
        return result


def _call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _model(*script: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(script=list(script), profile=_TOOL_TIER)


async def _loop(model: ScriptedChatModel, call: _RecordingCall | None = None, **options: Any) -> ModelLoop:
    tools = (
        [platform_tool_handle(name, f"The {name} tool.", call, {"type": "object"}) for name in call.results]
        if call
        else []
    )
    options.setdefault("instructions", "Be brief.")
    options.setdefault("max_steps", 5)
    return await build_model_loop(model, _PROVIDER, tools=tools, **options)


def _contents(messages: list[BaseMessage]) -> list[tuple[str, Any]]:
    return [(type(message).__name__, message.content) for message in messages]


def _cut_off_call(name: str = "lookup") -> dict[str, Any]:
    return {"name": name, "args": '{"q": "x', "id": "c9", "error": None, "type": "invalid_tool_call"}


class _ProviderAnswerError(Exception):
    """A provider's error answer, its HTTP status where the provider's client carries it."""

    def __init__(self, status: int) -> None:
        self.status_code = status
        super().__init__(f"the provider answered {status}")


class _FailingModel(ScriptedChatModel):
    """Raises ``error`` once its script is spent."""

    error: Any

    def _generate(self, messages: list[BaseMessage], *arguments: Any, **options: Any) -> ChatResult:
        if len(self.sent) < len(self.script):
            return super()._generate(messages, *arguments, **options)
        raise self.error


def _failing(error: Exception, *script: AIMessage) -> _FailingModel:
    return _FailingModel(script=list(script), error=error, profile=_TOOL_TIER)


# --- one run -------------------------------------------------------------------------------------


async def test_one_run_calls_a_tool_through_the_callers_call_and_ends_on_the_answer() -> None:
    call = _RecordingCall(lookup="found x")
    model = _model(answer(tool_calls=[_call("lookup", {"q": "x"}, "c1")]), answer("It is x."))
    loop = await _loop(model, call)

    state = await loop.run([HumanMessage("what is x?")])

    assert call.calls == [("lookup", {"q": "x"})]
    assert state["messages"][-1].content == "It is x."
    second = model.sent[1]
    assert isinstance(second[-1], ToolMessage)
    assert (second[-1].tool_call_id, second[-1].content) == ("c1", "found x")


async def test_a_run_with_no_thread_needs_a_message() -> None:
    loop = await _loop(_model())

    with pytest.raises(ValueError, match=r"^a model loop run with no thread needs at least one message$"):
        await loop.run([])


async def test_a_run_given_no_messages_goes_on_from_the_thread_its_caller_wrote() -> None:
    saver = InMemorySaver()
    await (await _loop(_model(answer("hello")), thread=LoopThread(saver, "t-1"))).run([HumanMessage("hi")])
    model = _model(answer("seen both"))
    loop = await _loop(model, thread=LoopThread(saver, "t-1"))

    await loop.write([HumanMessage("a missed line"), AIMessage("an answer seen elsewhere"), HumanMessage("now")])
    await loop.run()

    assert _contents(model.sent[0][1:]) == [
        ("HumanMessage", "hi"),
        ("AIMessage", "hello"),
        ("HumanMessage", "a missed line"),
        ("AIMessage", "an answer seen elsewhere"),
        ("HumanMessage", "now"),
    ]


async def test_a_write_needs_a_thread() -> None:
    loop = await _loop(_model())

    with pytest.raises(ValueError, match=r"^a model loop with no thread has nothing to write into$"):
        await loop.write([HumanMessage("hi")])


async def test_the_system_prompt_takes_the_providers_default_mark_and_stays_out_of_the_thread() -> None:
    model = _model(answer("hello"))
    saver = InMemorySaver()
    loop = await _loop(model, thread=LoopThread(saver, "t-1"))

    await loop.run([HumanMessage("hi")])

    system = model.sent[0][0]
    assert isinstance(system, SystemMessage)
    assert system.content == [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}]
    stored = (await loop.graph.aget_state({"configurable": {"thread_id": "t-1"}})).values["messages"]
    assert not any(isinstance(message, SystemMessage) for message in stored)


async def test_a_callers_system_content_kwargs_stand_in_the_defaults_place() -> None:
    model = _model(answer("hello"))
    loop = await _loop(model, system_content_kwargs={})

    await loop.run([HumanMessage("hi")])

    assert model.sent[0][0].content == "Be brief."


async def test_a_run_with_no_thread_has_no_saver_and_writes_nothing() -> None:
    loop = await _loop(_model(answer("hello")))

    await loop.run([HumanMessage("hi")])

    with pytest.raises(ValueError, match="No checkpointer set"):
        await loop.graph.aget_state({"configurable": {"thread_id": "t-1"}})


async def test_a_run_with_no_thread_made_by_a_tool_of_another_run_leaves_nothing_in_that_run_s_thread() -> None:
    inner = await _loop(_model(answer("inner answer")))

    async def nested(name: str, arguments: dict[str, Any]) -> str:
        state = await inner.run([HumanMessage("private")])
        return state["messages"][-1].text

    saver = InMemorySaver()
    outer = await build_model_loop(
        _model(answer(tool_calls=[_call("nested", {}, "c1")]), answer("done")),
        _PROVIDER,
        tools=[platform_tool_handle("nested", "The nested tool.", nested, {"type": "object"})],
        instructions="Be brief.",
        max_steps=5,
        thread=LoopThread(saver, "t-1"),
    )

    await outer.run([HumanMessage("go")])

    stored = saver.get_tuple({"configurable": {"thread_id": "t-1"}})
    assert stored is not None
    assert _contents(stored.checkpoint["channel_values"]["messages"]) == [
        ("HumanMessage", "go"),
        ("AIMessage", ""),
        ("ToolMessage", "inner answer"),
        ("AIMessage", "done"),
    ]
    assert list(saver.storage) == ["t-1"]
    assert list(saver.storage["t-1"]) == [""]


# --- the stack -----------------------------------------------------------------------------------


async def test_a_refused_tool_call_is_an_error_tool_message_and_the_loop_goes_on() -> None:
    call = _RecordingCall(lookup=ClientToolError("lookup", "tool lookup refused: q is required"))
    model = _model(answer(tool_calls=[_call("lookup", {}, "c1")]), answer("I could not look it up."))
    loop = await _loop(model, call)

    state = await loop.run([HumanMessage("what is x?")])

    error = model.sent[1][-1]
    assert isinstance(error, ToolMessage)
    assert (error.content, error.status) == ("tool lookup refused: q is required", "error")
    assert state["messages"][-1].content == "I could not look it up."


async def test_any_other_tool_failure_ends_the_run() -> None:
    call = _RecordingCall(lookup=RuntimeError("a platform fault"))
    loop = await _loop(_model(answer(tool_calls=[_call("lookup", {}, "c1")])), call)

    with pytest.raises(RuntimeError) as raised:
        await loop.run([HumanMessage("what is x?")])

    assert raised.value.args == ("a platform fault",)


async def test_media_content_reaches_the_model_block_by_block_in_its_order() -> None:
    content = [
        TextContent(type="text", text="the chart"),
        Image(data=b"png-bytes", format="png").to_image_content(),
        ResourceLink(type="resource_link", uri=AnyUrl("file:///a.txt"), name="a"),
    ]
    call = _RecordingCall(render=content)
    model = _model(answer(tool_calls=[_call("render", {}, "c1")]), answer("A picture."))
    loop = await _loop(model, call)

    await loop.run([HumanMessage("draw")])

    carried = model.sent[1][-1]
    assert isinstance(carried, ToolMessage)
    blocks: Any = carried.content
    assert [{key: value for key, value in block.items() if key != "id"} for block in blocks] == [
        {"type": "text", "text": "the chart"},
        {"type": "image", "base64": base64.b64encode(b"png-bytes").decode(), "mime_type": "image/png"},
        {
            "type": "text",
            "text": '{"name": "a", "title": null, "uri": "file:///a.txt", "description": null, "mimeType": null, '
            '"size": null, "icons": null, "annotations": null, "_meta": null, "type": "resource_link"}',
        },
    ]


async def test_content_holding_an_audio_block_ends_the_run_with_the_uncarried_media_error() -> None:
    content = [TextContent(type="text", text="a recording"), Audio(data=b"wav-bytes", format="wav").to_audio_content()]
    call = _RecordingCall(listen=content)
    model = _model(answer(tool_calls=[_call("listen", {}, "c1")]), answer("I heard it."))
    loop = await _loop(model, call)

    with pytest.raises(UncarriedMediaResultError) as raised:
        await loop.run([HumanMessage("listen")])

    assert str(raised.value) == "tool listen answered audio, which the model call does not pass to the model"
    assert len(model.sent) == 1


async def test_the_step_bound_counts_model_requests_and_raises_at_the_bound() -> None:
    call = _RecordingCall(lookup="again")
    model = _model(*(answer(tool_calls=[_call("lookup", {}, f"c{n}")]) for n in range(3)))
    loop = await _loop(model, call, max_steps=2)

    with pytest.raises(ModelCallLimitExceededError):
        await loop.run([HumanMessage("loop")])

    assert len(model.sent) == 2


class _OrderMiddleware(AgentMiddleware):
    """Notes, before each model request, the step bound's count of the run's requests."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: list[int] = []

    async def abefore_model(self, state: Any, runtime: Any) -> None:
        self.counts.append(state.get("run_model_call_count", 0))


async def test_the_requests_a_run_made_before_count_against_the_step_bound() -> None:
    call = _RecordingCall(lookup="found")
    asking = [answer(tool_calls=[_call("lookup", {}, f"c{index}")]) for index in range(3)]
    model = _model(*asking)
    loop = await _loop(model, call, max_steps=3, requests_made=2)

    with pytest.raises(ModelCallLimitExceededError):
        await loop.run([HumanMessage("go")])

    assert len(model.sent) == 1
    assert loop.requests_made == 3


#: How the providers' adapters tell of an answer its length cut.
_CUT = [
    {"finish_reason": "length"},
    {"finish_reason": "max_tokens", "normalized_finish_reason": "length"},
    {"incomplete_details": {"reason": "max_output_tokens"}},
    {"done_reason": "length"},
]


def _cut_answer(name: str, text: str = "", told: dict[str, Any] = _CUT[0]) -> AIMessage:
    """An answer its length cut inside a call of ``name``."""
    cut = answer(text, invalid_tool_calls=[_cut_off_call(name)])
    cut.response_metadata.update(told)
    return cut


async def _streamed(loop: ModelLoop) -> None:
    """Read a streamed run to its end."""
    async for _ in loop.stream([HumanMessage("go")]):
        pass


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("text", ["", "It is x."])
@pytest.mark.parametrize("told", _CUT)
async def test_a_call_in_an_answer_its_length_cut_raises_runs_no_tool_and_stays_out_of_the_thread(
    told: dict[str, Any], text: str, streamed: bool
) -> None:
    saver, call = InMemorySaver(), _RecordingCall(lookup="found")
    # Streamed, the library completes the arguments that came: the call reads as a whole one.
    model = StreamingScriptedChatModel(script=[_cut_answer("lookup", text, told), answer("done")])
    loop = await _loop(model, call, thread=LoopThread(saver, "t-1"))

    with pytest.raises(CutOffToolCallError, match="cut off by its length inside or beside a call of 'lookup'"):
        await (_streamed(loop) if streamed else loop.run([HumanMessage("go")]))

    assert call.calls == []
    assert _contents(await loop.history()) == [("HumanMessage", "go")]


class _RepeatsItsEnd(StreamingScriptedChatModel):
    """Streams each answer's end, all its metadata but the model's name, in two chunks."""

    def _stream(self, *arguments: Any, **options: Any) -> Iterator[ChatGenerationChunk]:
        for chunk in super()._stream(*arguments, **options):
            yield chunk
            if told := {k: v for k, v in chunk.message.response_metadata.items() if k != "model_name"}:
                yield ChatGenerationChunk(message=AIMessageChunk(content="", response_metadata=told))


@pytest.mark.parametrize("told", _CUT[:2])
async def test_a_cut_that_a_stream_tells_twice_raises_and_runs_no_tool(told: dict[str, Any]) -> None:
    call = _RecordingCall(lookup="found")
    loop = await _loop(_RepeatsItsEnd(script=[_cut_answer("lookup", told=told), answer("done")]), call)

    with pytest.raises(CutOffToolCallError, match="'lookup'"):
        await _streamed(loop)

    assert call.calls == []


async def test_a_whole_end_that_a_stream_tells_twice_raises_nothing() -> None:
    call = _RecordingCall(lookup="found")
    script = [answer(tool_calls=[_call("lookup", {"q": "x"}, "c1")]), answer("It is x.")]
    for message, reason in zip(script, ("tool_calls", "stop"), strict=True):
        message.response_metadata.update({"finish_reason": reason, "normalized_finish_reason": reason})
    model = _RepeatsItsEnd(script=script)

    await _streamed(await _loop(model, call))

    assert call.calls == [("lookup", {"q": "x"})]
    assert len(model.sent) == 2


async def test_an_answer_its_length_cut_that_calls_no_tool_is_the_answer() -> None:
    cut = answer("It is")
    cut.response_metadata.update(_CUT[0])

    assert (await (await _loop(_model(cut))).run([HumanMessage("go")]))["messages"][-1].text == "It is"


@pytest.mark.parametrize("name", ["lookup", "Place"])
async def test_beside_a_structured_answer_only_a_cut_call_of_a_tool_of_the_loop_raises(name: str) -> None:
    schema = {"title": "Place", "type": "object", "properties": {"q": {"type": "string"}, "n": {"type": "integer"}}}
    schema["required"] = ["q", "n"]
    call = _RecordingCall(lookup="found")
    model = StreamingScriptedChatModel(
        script=[_cut_answer(name), answer(tool_calls=[_call("Place", {"q": "x", "n": 1}, "c1")])], profile=_TOOL_TIER
    )
    loop = await _loop(model, call, rail=structured_output_rail(model, _PROVIDER, schema, binds_tools=True, retries=3))

    if name == "lookup":
        with pytest.raises(CutOffToolCallError, match="'lookup'"):
            await _streamed(loop)
    else:
        await _streamed(loop)
        assert "n" in model.sent[1][-1].text
    assert call.calls == []
    assert len(model.sent) == (1 if name == "lookup" else 2)


_CITY = {
    "title": "Place",
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}


def _city_answer(tier: str, told: dict[str, Any]) -> AIMessage:
    """An answer of ``{"city": "Ro"}`` in the way ``tier`` gives it, its end as ``told``."""
    given = answer('{"city":"Ro"}') if tier == "native" else answer(tool_calls=[_call("Place", {"city": "Ro"}, "c1")])
    given.response_metadata.update(told)
    return given


async def _city_loop(tier: str, told: dict[str, Any], **options: Any) -> tuple[StreamingScriptedChatModel, ModelLoop]:
    profile: ModelProfile = {"structured_output": True} if tier == "native" else _TOOL_TIER
    model = StreamingScriptedChatModel(script=[_city_answer(tier, told), answer("done")], profile=profile)
    rail = structured_output_rail(model, _PROVIDER, _CITY, binds_tools=False, retries=3)
    assert bool(rail.tool_names) is (tier == "tool")
    return model, await _loop(model, rail=rail, **options)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("tier", ["native", "tool"])
@pytest.mark.parametrize("told", _CUT)
async def test_a_structured_answer_its_length_cut_raises_though_it_fits_its_schema(
    told: dict[str, Any], tier: str, streamed: bool
) -> None:
    model, loop = await _city_loop(tier, told, thread=LoopThread(InMemorySaver(), "t-1"))

    with pytest.raises(CutOffStructuredAnswerError, match="structured answer was cut off by its length"):
        await (_streamed(loop) if streamed else loop.run([HumanMessage("go")]))

    assert len(model.sent) == 1
    assert _contents(await loop.history()) == [("HumanMessage", "go")]


@pytest.mark.parametrize("tier", ["native", "tool"])
@pytest.mark.parametrize("told", [{}, {"finish_reason": "stop"}, {"finish_reason": "unheard_of"}])
async def test_a_structured_answer_not_told_as_cut_is_the_answer(told: dict[str, Any], tier: str) -> None:
    _, loop = await _city_loop(tier, told)

    assert (await loop.run([HumanMessage("go")]))["structured_response"] == {"city": "Ro"}


@pytest.mark.parametrize(
    ("tier", "failure"),
    [("native", "Native structured output expected valid JSON"), ("tool", "no structured answer was returned")],
)
async def test_an_answer_that_says_nothing_under_a_response_format_is_re_asked_without_it(
    tier: str, failure: str
) -> None:
    model, loop = await _city_loop(tier, {})
    model.script = [answer(), _city_answer(tier, {})]

    state = await loop.run([HumanMessage("go")])

    assert state["structured_response"] == {"city": "Ro"}
    first, second = model.sent
    assert second[:-1] == first
    assert isinstance(second[-1], HumanMessage)
    assert failure in second[-1].text


@pytest.mark.parametrize("text", ["", "It is x."])
async def test_a_broken_call_ends_the_run_and_the_next_message_tells_the_model(text: str) -> None:
    thread = LoopThread(InMemorySaver(), "t-1")
    first = _model(answer(text, invalid_tool_calls=[_cut_off_call()]))
    second = _model(answer("went on"))

    ended = await (await _loop(first, _RecordingCall(lookup="found"), thread=thread)).run([HumanMessage("go")])
    assert ended["messages"][-1].text == text

    ended = await (await _loop(second, _RecordingCall(lookup="found"), thread=thread)).run([HumanMessage("again")])
    assert ended["messages"][-1].text == "went on"
    (told,) = [message for message in second.sent[0] if isinstance(message, ToolMessage)]
    assert (told.tool_call_id, told.status) == ("c9", "error")


@pytest.mark.parametrize(("status", "refused"), [(400, True), (413, True), (422, True), (401, False), (503, False)])
async def test_only_a_refusal_of_the_first_request_itself_is_told(status: int, refused: bool) -> None:
    loop = await _loop(_failing(_ProviderAnswerError(status)))

    with pytest.raises(_ProviderAnswerError):
        await loop.run([HumanMessage("go")])

    assert loop.first_request_refused is refused


async def test_a_status_the_providers_error_was_raised_from_is_read() -> None:
    wrapped = RuntimeError("wrapped by the client")
    wrapped.__cause__ = _ProviderAnswerError(422)
    loop = await _loop(_failing(wrapped))

    with pytest.raises(RuntimeError, match="wrapped by the client"):
        await loop.run([HumanMessage("go")])

    assert loop.first_request_refused


async def test_a_refusal_of_a_later_request_is_not_the_first_ones() -> None:
    model = _failing(_ProviderAnswerError(400), answer(tool_calls=[_call("lookup", {}, "c1")]))
    loop = await _loop(model, _RecordingCall(lookup="found"))

    with pytest.raises(_ProviderAnswerError):
        await loop.run([HumanMessage("go")])

    assert not loop.first_request_refused


async def test_a_callers_middleware_runs_before_the_step_bound() -> None:
    caller = _OrderMiddleware()
    call = _RecordingCall(lookup="again")
    model = _model(*(answer(tool_calls=[_call("lookup", {}, f"c{n}")]) for n in range(2)))
    loop = await _loop(model, call, max_steps=1, middlewares=[caller])

    with pytest.raises(ModelCallLimitExceededError):
        await loop.run([HumanMessage("loop")])

    assert caller.counts == [0, 1]


class _RaisingMiddleware(AgentMiddleware):
    """Raises before the first model request."""

    async def abefore_model(self, state: Any, runtime: Any) -> None:
        raise RuntimeError("the caller's hook failed")


async def test_a_callers_middleware_that_raises_ends_the_run_with_its_error() -> None:
    model = _model(answer("never sent"))
    loop = await _loop(model, middlewares=[_RaisingMiddleware()])

    with pytest.raises(RuntimeError) as raised:
        await loop.run([HumanMessage("hi")])

    assert raised.value.args == ("the caller's hook failed",)
    assert model.sent == []


async def test_the_history_shaping_runs_inside_the_context_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["context_editing"]')
    context_overflow_settings.cache_clear()
    order: list[str] = []
    for name, middleware in (("history", RollingCacheMarkMiddleware), ("overflow", ContextEditingMiddleware)):
        wrapped = middleware.awrap_model_call

        async def noting(self: Any, request: Any, handler: Any, _name: str = name, _wrapped: Any = wrapped) -> Any:
            order.append(_name)
            return await _wrapped(self, request, handler)

        monkeypatch.setattr(middleware, "awrap_model_call", noting)
    caller = _OrderMiddleware()
    call = _RecordingCall(lookup="again")
    model = _model(*(answer(tool_calls=[_call("lookup", {}, f"c{n}")]) for n in range(2)))
    try:
        loop = await _loop(model, call, max_steps=1, middlewares=[caller])
    finally:
        context_overflow_settings.cache_clear()

    with pytest.raises(ModelCallLimitExceededError):
        await loop.run([HumanMessage("loop")])

    assert caller.counts == [0, 1]
    assert order == ["overflow", "history"]


async def test_the_loop_hands_the_context_overflow_its_own_model(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[tuple[BaseChatModel, BaseChatModel | None]] = []

    async def overflow(
        model: BaseChatModel, *, summary_model: BaseChatModel | None, **_given: Any
    ) -> list[AgentMiddleware]:
        given.append((model, summary_model))
        return []

    monkeypatch.setattr(loop_module, "context_overflow_middlewares", overflow)
    model, summary = _model(), _model()
    await _loop(model)
    await _loop(model, summary_llm=summary)

    assert given == [(model, None), (model, summary)]


async def test_a_history_clearing_brings_under_the_trigger_is_not_summarized(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "CONTEXT_OVERFLOW_METHODS": '["context_editing", "summarization"]',
        "CONTEXT_EDITING_TRIGGER_TOKENS": "100",
        "CONTEXT_EDITING_KEEP_TOOL_RESULTS": "1",
        "SUMMARIZATION_MIDDLEWARE_TRIGGER_TOKENS": "300",
        "SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES": "1",
    }.items():
        monkeypatch.setenv(name, value)
    caches = (context_overflow_settings, context_editing_settings, summarization_middleware_settings)
    for cached in caches:
        cached.cache_clear()
    try:
        calls = [answer(tool_calls=[_call("lookup", {}, f"c{index}")]) for index in range(3)]
        model = _model(*calls, answer("done"))
        loop = await _loop(model, _RecordingCall(lookup="x" * 800))
        state = await loop.run([HumanMessage("go")])
    finally:
        for cached in caches:
            cached.cache_clear()

    assert state["messages"][-1].text == "done"
    assert len(model.sent) == 4
    results = [message.content for message in model.sent[-1] if isinstance(message, ToolMessage)]
    assert results == ["[cleared]", "[cleared]", "x" * 800]


@pytest.fixture
def other_installation(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """An installation that trims, at a budget the tests' histories stay under."""
    monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["trimming"]')
    monkeypatch.setenv("TRIMMING_MIDDLEWARE_MAX_TOKENS", "5000")
    reset_all_settings()
    yield
    monkeypatch.undo()
    reset_all_settings()


def _long_talk() -> list[BaseMessage]:
    return [HumanMessage("old " * 200), AIMessage("older answer " * 100), HumanMessage("now")]


@pytest.mark.usefixtures("other_installation")
async def test_a_loop_with_its_own_trimming_budget_trims_to_it() -> None:
    own = ContextOverflowOwn.model_validate({"trimming": {"max_tokens": 60}})
    model, by_the_installation = _model(answer("done")), _model(answer("done"))

    await (await _loop(model, context_overflow=ContextOverflowEffective.of(own))).run(_long_talk())
    await (await _loop(by_the_installation)).run(_long_talk())

    assert [message.text for message in model.sent[0][1:]] == ["now"]
    assert len(by_the_installation.sent[0][1:]) == 3


@pytest.mark.usefixtures("other_installation")
async def test_a_loop_with_its_own_summarization_summarizes_at_its_trigger_with_its_prompt() -> None:
    own = ContextOverflowOwn.model_validate(
        {
            "methods": ["summarization"],
            "summarization": {
                "trigger_tokens": 100,
                "keep_messages": 1,
                "summary_prompt": {"content": "In one line."},
            },
        }
    )
    model = _model(answer("a summary"), answer("done"))
    app = SimpleNamespace(storage=SimpleNamespace(resource_manager=StoredTemplates()))

    with tai42_app.bound(app):
        loop = await _loop(model, context_overflow=ContextOverflowEffective.of(own))
    await loop.run(_long_talk())

    asked, answered = model.sent
    assert asked[0].text.startswith("In one line.")
    assert "a summary" in answered[1].text
    assert answered[-1].text == "now"
    assert "older answer" not in "".join(message.text for message in answered)


@pytest.fixture
def stacks(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The middleware names of each loop built from now on, outermost first."""
    built: list[list[str]] = []
    create_agent = loop_module.create_agent

    def noting(*arguments: Any, middleware: Any, **options: Any) -> Any:
        built.append([type(one).__name__ for one in middleware])
        return create_agent(*arguments, middleware=middleware, **options)

    monkeypatch.setattr(loop_module, "create_agent", noting)
    return built


async def test_the_stop_stands_after_the_callers_middlewares_and_before_the_step_bound(stacks: list[list[str]]) -> None:
    await _loop(_model(), _RecordingCall(show="shown"), middlewares=[_OrderMiddleware()], stop_after=["show"])
    await _loop(_model(), _RecordingCall(show="shown"), middlewares=[_OrderMiddleware()])

    stopping, plain = stacks
    assert stopping[:3] == ["_OrderMiddleware", "StopAfterTools", "StepBound"]
    assert plain[:2] == ["_OrderMiddleware", "StepBound"]


async def test_the_history_shaping_stands_inside_the_rail_and_outside_the_requests_watch(
    stacks: list[list[str]],
) -> None:
    await _city_loop("tool", {})
    await _loop(_model())

    railed, plain = stacks
    shaping_and_watch = ["RollingCacheMarkMiddleware", "EmptyAnswerMiddleware", "ModelRequestsMiddleware"]
    assert railed[-4:] == ["StructuredOutputRailMiddleware", *shaping_and_watch]
    assert plain[-4:] == ["ToolErrorMiddleware", *shaping_and_watch]


async def test_instructions_and_a_newest_message_over_the_budget_together_raise() -> None:
    budget = trimming_middleware_settings().max_tokens
    instructions, newest = "i " * budget, HumanMessage("m " * budget)
    for part in (SystemMessage(instructions), newest):
        assert count_tokens_approximately([part]) < budget
    model = _model(answer("never sent"))
    loop = await _loop(model, instructions=instructions)

    with pytest.raises(TrimmingBudgetTooSmallError):
        await loop.run([newest])

    assert model.sent == []


async def test_the_rail_answers_with_the_validated_structured_value() -> None:
    model = _model(answer(tool_calls=[_call("Answer", {"value": 7}, "c1")]))
    rail = structured_output_rail(model, _PROVIDER, _SCHEMA, binds_tools=False, retries=3)
    loop = await _loop(model, rail=rail)

    state = await loop.run([HumanMessage("seven?")])

    assert state["structured_response"] == {"value": 7}


# --- the usage sum -------------------------------------------------------------------------------


async def test_the_runs_figures_are_summed_over_its_responses() -> None:
    call = _RecordingCall(lookup="x")
    loop = await _loop(
        _model(answer(tool_calls=[_call("lookup", {}, "c1")], usage=(10, 2)), answer("done", usage=(20, 3))), call
    )

    await loop.run([HumanMessage("go")])

    total = loop.usage_total()
    assert (total["input_tokens"], total["output_tokens"], total["total_tokens"]) == (30, 5, 35)


async def test_a_response_with_no_figures_is_the_loops_loud_end() -> None:
    loop = await _loop(_model(answer("done", usage=None)))

    await loop.run([HumanMessage("go")])

    with pytest.raises(UsageFiguresMissingError, match=r"^the model's response carried no usage figures$"):
        loop.usage_total()


# --- the thread ----------------------------------------------------------------------------------


class _UnreadableSaver(InMemorySaver):
    """A saver whose every read raises."""

    async def aget_tuple(self, config: Any) -> Any:
        raise RuntimeError("the saver cannot read")


class _UnwritableSaver(InMemorySaver):
    """A saver whose every checkpoint write raises."""

    async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        raise RuntimeError("the saver cannot write")


@pytest.mark.parametrize(
    ("saver", "text"),
    [(_UnreadableSaver(), "the saver cannot read"), (_UnwritableSaver(), "the saver cannot write")],
    ids=["read", "write"],
)
async def test_a_saver_that_raises_ends_the_run_with_its_error_before_any_model_request(
    saver: InMemorySaver, text: str
) -> None:
    model = _model(answer("never sent"))
    loop = await _loop(model, thread=LoopThread(saver, "t-1"))

    with pytest.raises(RuntimeError) as raised:
        await loop.run([HumanMessage("hi")])

    assert raised.value.args == (text,)
    assert model.sent == []


async def test_a_second_run_of_one_thread_reads_the_first() -> None:
    saver = InMemorySaver()
    await (await _loop(_model(answer("hello")), thread=LoopThread(saver, "t-1"))).run([HumanMessage("hi")])
    model = _model(answer("again to you"))

    await (await _loop(model, thread=LoopThread(saver, "t-1"))).run([HumanMessage("again")])

    assert _contents(model.sent[0][1:]) == [
        ("HumanMessage", "hi"),
        ("AIMessage", "hello"),
        ("HumanMessage", "again"),
    ]


async def test_an_answer_that_says_nothing_is_not_sent_with_the_threads_next_request() -> None:
    saver = InMemorySaver()
    await (await _loop(_model(answer()), thread=LoopThread(saver, "t-1"))).run([HumanMessage("first")])
    model = _model(answer("two"))

    await (await _loop(model, thread=LoopThread(saver, "t-1"))).run([HumanMessage("second")])

    assert _contents(model.sent[0][1:]) == [("HumanMessage", "first"), ("HumanMessage", "second")]


async def test_a_run_from_an_earlier_checkpoint_leaves_what_followed_it_out() -> None:
    saver = InMemorySaver()
    first = await _loop(_model(answer("one back")), thread=LoopThread(saver, "t-1"))
    await first.run([HumanMessage("one")])
    after_first = (await first.graph.aget_state({"configurable": {"thread_id": "t-1"}})).config
    await (await _loop(_model(answer("two back")), thread=LoopThread(saver, "t-1"))).run([HumanMessage("two")])
    model = _model(answer("three back"))
    loop = await _loop(model, thread=LoopThread(saver, "t-1", after_first.get("configurable", {})["checkpoint_id"]))

    await loop.run([HumanMessage("three")])

    assert _contents(model.sent[0][1:]) == [
        ("HumanMessage", "one"),
        ("AIMessage", "one back"),
        ("HumanMessage", "three"),
    ]
    head = await loop.graph.aget_state({"configurable": {"thread_id": "t-1"}})
    assert head.values["messages"][-1].content == "three back"


async def test_a_tool_call_left_unanswered_is_answered_as_interrupted_before_the_input() -> None:
    saver = InMemorySaver()
    holder = await _loop(_model(), thread=LoopThread(saver, "t-1"))
    left = AIMessage("", tool_calls=[_call("lookup", {}, "c1"), _call("lookup", {}, "c2")])
    answered = ToolMessage("found", tool_call_id="c1", name="lookup")
    await write_thread_messages(
        holder.graph, {"configurable": {"thread_id": "t-1"}}, [HumanMessage("q"), left, answered]
    )
    model = _model(answer("sorry, go on"))

    await (await _loop(model, thread=LoopThread(saver, "t-1"))).run([HumanMessage("and now?")])

    sent = model.sent[0]
    interrupted = sent[4]
    assert isinstance(interrupted, ToolMessage)
    assert (interrupted.tool_call_id, interrupted.content, interrupted.status) == (
        "c2",
        INTERRUPTED_TOOL_RESULT,
        "error",
    )
    assert _contents(sent[1:4]) == [("HumanMessage", "q"), ("AIMessage", ""), ("ToolMessage", "found")]
    assert _contents(sent[5:]) == [("HumanMessage", "and now?")]


async def _cut_off_while_a_tool_ran(saver: InMemorySaver) -> str:
    """Cut off a run on ``t-1`` with one tool of its step finished and one running; the id of the point it stands at."""

    async def call(name: str, _arguments: dict[str, Any]) -> Any:
        return "found" if name == "lookup" else await asyncio.Event().wait()

    asking = answer(tool_calls=[_call("lookup", {}, "c1"), _call("endless", {}, "c2")])
    tools = [
        platform_tool_handle(name, f"The {name} tool.", call, {"type": "object"}) for name in ("lookup", "endless")
    ]
    loop = await build_model_loop(
        _model(asking),
        _PROVIDER,
        tools=tools,
        instructions="Be brief.",
        max_steps=5,
        thread=LoopThread(saver, "t-1"),
    )
    running = asyncio.create_task(loop.run([HumanMessage("q")]))

    async def found() -> bool:
        latest = saver.get_tuple({"configurable": {"thread_id": "t-1"}})
        return latest is not None and any("found" in str(value) for _, _, value in latest.pending_writes or [])

    await poll_until(found)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    latest = saver.get_tuple({"configurable": {"thread_id": "t-1"}})
    assert latest is not None
    return latest.checkpoint["id"]


@pytest.mark.parametrize("named", [False, True])
async def test_a_finished_result_of_a_cut_off_step_stands_beside_the_interrupted_call(named: bool) -> None:
    saver = InMemorySaver()
    latest = await _cut_off_while_a_tool_ran(saver)
    model = _model(answer("sorry, go on"))

    thread = LoopThread(saver, "t-1", latest if named else None)
    await (await _loop(model, thread=thread)).run([HumanMessage("and now?")])

    assert _contents(model.sent[0][1:]) == [
        ("HumanMessage", "q"),
        ("AIMessage", ""),
        ("ToolMessage", "found"),
        ("ToolMessage", INTERRUPTED_TOOL_RESULT),
        ("HumanMessage", "and now?"),
    ]


async def test_an_earlier_checkpoint_of_a_cut_off_step_is_read_as_its_record_holds_it() -> None:
    saver = InMemorySaver()
    cut_off = await _cut_off_while_a_tool_ran(saver)
    await (await _loop(_model(answer("went on")), thread=LoopThread(saver, "t-1"))).run([HumanMessage("two")])
    model = _model(answer("again"))

    await (await _loop(model, thread=LoopThread(saver, "t-1", cut_off))).run([HumanMessage("three")])

    assert _contents(model.sent[0][1:]) == [
        ("HumanMessage", "q"),
        ("AIMessage", ""),
        ("ToolMessage", INTERRUPTED_TOOL_RESULT),
        ("ToolMessage", INTERRUPTED_TOOL_RESULT),
        ("HumanMessage", "three"),
    ]


async def test_a_thread_whose_last_answer_called_nothing_is_written_as_it_is() -> None:
    saver = InMemorySaver()
    await (await _loop(_model(answer("hello")), thread=LoopThread(saver, "t-1"))).run([HumanMessage("hi")])
    model = _model(answer("fine"))

    await (await _loop(model, thread=LoopThread(saver, "t-1"))).run([HumanMessage("how are you?")])

    assert not any(isinstance(message, ToolMessage) for message in model.sent[0])


# --- the stream ----------------------------------------------------------------------------------


async def test_the_stream_is_the_projection_of_the_run() -> None:
    call = _RecordingCall(lookup="found x")
    asking = answer(tool_calls=[_call("lookup", {"q": "x"}, "c1")])
    final = answer("It is x.")
    asking.id, final.id = "ai-1", "ai-2"
    loop = await _loop(_model(asking, final), call, thread=LoopThread(InMemorySaver(), "t-1"))

    events = [event async for event in loop.stream([HumanMessage("what is x?")])]

    steps = [event for event in events if event.name != "message.delta"]
    assert steps[0] == LoopEvent("tool.call", {"call_id": "c1", "name": "lookup", "arguments": {"q": "x"}}, "ai-1")
    assert steps[1].name == "tool.result"
    assert steps[1].data == {"call_id": "c1", "name": "lookup", "ok": True, "result": "found x"}
    assert steps[2:] == [LoopEvent("message.final", {"text": "It is x."}, "ai-2")]
    assert [event.data["text"] for event in events if event.name == "message.delta"] == ["It is x."]


async def test_the_stream_leaves_the_rails_call_out() -> None:
    model = _model(answer(tool_calls=[_call("Answer", {"value": 7}, "c1")]))
    loop = await _loop(model, rail=structured_output_rail(model, _PROVIDER, _SCHEMA, binds_tools=False, retries=3))

    events = [event async for event in loop.stream([HumanMessage("seven?")])]

    assert [event.name for event in events] == ["message.final"]
    assert events[0].data["structured"] == {"value": 7}


async def test_a_run_with_no_rail_streams_its_answer_word_by_word() -> None:
    loop = await _loop(StreamingScriptedChatModel(script=[answer("It is x.")], profile=_TOOL_TIER))

    events = [event async for event in loop.stream([HumanMessage("what is x?")])]

    assert [(event.name, event.data) for event in events] == [
        ("message.delta", {"text": "It"}),
        ("message.delta", {"text": " is"}),
        ("message.delta", {"text": " x."}),
        ("message.final", {"text": "It is x."}),
    ]


async def test_a_structured_run_streams_no_text_of_an_answer_the_rail_rejects() -> None:
    model = StreamingScriptedChatModel(
        script=[
            answer("rejected text"),
            answer("rejected call", tool_calls=[_call("Answer", {"value": "seven"}, "s0")]),
            answer(tool_calls=[_call("Answer", {"value": 7}, "s1")]),
        ],
        profile=_TOOL_TIER,
    )
    loop = await _loop(model, rail=structured_output_rail(model, _PROVIDER, _SCHEMA, binds_tools=False, retries=3))

    events = [event async for event in loop.stream([HumanMessage("seven?")])]

    assert [(event.name, event.data) for event in events] == [
        ("message.final", {"text": "", "structured": {"value": 7}})
    ]
    assert len(model.sent) == 3


async def test_a_structured_run_streams_a_steps_text_whole_once_the_rail_has_judged_it() -> None:
    call = _RecordingCall(lookup="found x")
    model = StreamingScriptedChatModel(
        script=[
            answer("let me check", tool_calls=[_call("lookup", {"q": "x"}, "c1")]),
            answer("rejected call", tool_calls=[_call("Answer", {"value": "seven"}, "s0")]),
            answer(tool_calls=[_call("Answer", {"value": 7}, "s1")]),
        ],
        profile=_TOOL_TIER,
    )
    loop = await _loop(model, call, rail=structured_output_rail(model, _PROVIDER, _SCHEMA, binds_tools=True, retries=3))

    events = [event async for event in loop.stream([HumanMessage("seven?")])]

    assert [(event.name, event.data) for event in events] == [
        ("message.delta", {"text": "let me check"}),
        ("tool.call", {"call_id": "c1", "name": "lookup", "arguments": {"q": "x"}}),
        ("tool.result", {"call_id": "c1", "name": "lookup", "ok": True, "result": "found x"}),
        ("message.final", {"text": "", "structured": {"value": 7}}),
    ]


async def test_a_structured_runs_figures_count_every_attempt_the_rail_judged() -> None:
    model = StreamingScriptedChatModel(
        script=[
            answer("rejected text", usage=(10, 2)),
            answer(tool_calls=[_call("Answer", {"value": 7}, "s1")], usage=(20, 3)),
        ],
        profile=_TOOL_TIER,
    )
    loop = await _loop(model, rail=structured_output_rail(model, _PROVIDER, _SCHEMA, binds_tools=False, retries=3))

    [event async for event in loop.stream([HumanMessage("seven?")])]

    total = loop.usage_total()
    assert (total["input_tokens"], total["output_tokens"], total["total_tokens"]) == (30, 5, 35)


async def test_a_run_whose_history_is_trimmed_streams_its_own_tool_calls_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRIMMING_MIDDLEWARE_MAX_TOKENS", "160")
    call = _RecordingCall(lookup="x w " * 40)
    saver = InMemorySaver()
    first = _model(answer(tool_calls=[_call("lookup", {"q": 1}, "k1")]), answer("a"))
    await (await _loop(first, call, thread=LoopThread(saver, "t-1"))).run([HumanMessage("r1")])
    second = _model(
        answer(tool_calls=[_call("lookup", {"q": 2}, "k2")]),
        answer(tool_calls=[_call("lookup", {"q": 3}, "k3")]),
        answer("b"),
    )
    loop = await _loop(second, call, thread=LoopThread(saver, "t-1"))

    events = [event async for event in loop.stream([HumanMessage("r2")])]

    assert [(event.name, event.data.get("call_id")) for event in events if event.name.startswith("tool.")] == [
        ("tool.call", "k2"),
        ("tool.result", "k2"),
        ("tool.call", "k3"),
        ("tool.result", "k3"),
    ]


# --- the recording -------------------------------------------------------------------------------


async def test_the_loops_graph_names_its_steps_as_the_projection_reads_them() -> None:
    loop = await _loop(_model(answer("It is x.")), _RecordingCall(lookup="found x"))

    assert {MODEL_NODE, TOOLS_NODE} <= set(loop.graph.nodes)


async def test_a_run_records_each_model_request_under_the_lineage_in_grouping_steps(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    context = TraceContext(trace_id="1" * 32, parent_span_id="c" * 16)
    call = _RecordingCall(lookup="found x")
    loop = await _loop(_model(answer(tool_calls=[_call("lookup", {}, "c1")]), answer("It is x.")), call, trace=context)

    await loop.run([HumanMessage("what is x?")])

    observations = finished_observations(writer, exporter)
    root = next(o for o in observations if o.parent_id == "c" * 16)
    groups = {o.id: o for o in observations if o.name in ("model", "tools")}
    assert {o.name for o in groups.values()} == {"model", "tools"}
    for group in groups.values():
        assert (group.metadata or {})["tai42.step_role"] == StepRole.GROUPING.value
    requests = [o for o in observations if o.kind is SpanKind.LLM]
    assert len(requests) == 2
    assert all(groups[request.parent_id].name == "model" for request in requests if request.parent_id)
    assert all(o.trace_id == root.trace_id for o in observations)


class _RefusingModel(ScriptedChatModel):
    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the provider refused")


async def test_an_error_a_model_request_raised_is_told_apart_from_any_other() -> None:
    loop = await _loop(_RefusingModel(script=[], profile=_TOOL_TIER))
    with pytest.raises(RuntimeError) as raised:
        await loop.run([HumanMessage("hi")])
    assert loop.model_request_error(raised.value) is raised.value
    assert loop.model_request_error(RuntimeError("the provider refused")) is None


async def test_the_error_of_the_summary_s_request_is_a_model_request_s() -> None:
    refused = RuntimeError("the provider refused")
    own = ContextOverflowOwn.model_validate(
        {"methods": ["summarization"], "summarization": {"trigger_tokens": 100, "keep_messages": 1}}
    )
    loop = await _loop(
        _model(answer("never")), summary_llm=_failing(refused), context_overflow=ContextOverflowEffective.of(own)
    )
    with pytest.raises(RuntimeError) as raised:
        await loop.run(_long_talk())
    assert loop.model_request_error(raised.value) is refused
