"""How one request to a chat model ends where the provider says it ended the answer in an error."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tai42_contract.monitoring import TokenUsage, TraceContext
from tai42_contract.tools import collect_dispatch_usage

from tai42_kit.llm import models
from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.monitoring_callbacks import MonitoringCallbackHandler
from tai42_kit.llm.platform_tools import platform_tool_handle
from tai42_kit.llm.request_end import AnswerEndedInErrorError
from tai42_kit.llm.run_trace import bind_run_trace
from tai42_kit.llm.settings import (
    context_overflow_settings,
    summarization_middleware_settings,
)
from tai42_kit.llm.structured_rail import structured_output_rail
from tai42_kit.llm.usage import RunUsageCallbackHandler
from tai42_kit.monitoring.otel import OtelWriter

from ._provider_stub import VENDOR_IMPORT_WARNINGS
from .conftest import finished_observations

pytestmark = VENDOR_IMPORT_WARNINGS

_CONTEXT = TraceContext(trace_id="1" * 32, parent_span_id="c" * 16)
_USAGE = {"prompt_tokens": 3, "completion_tokens": 7, "total_tokens": 10}
_CALL = {"index": 0, "id": "c1abcdefg", "type": "function", "function": {"name": "lookup", "arguments": '{"q": "x"}'}}
_SCHEMA = {
    "title": "Answer",
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}


def _message(text: str = "", *, called: bool = False) -> dict[str, Any]:
    return {"role": "assistant", "content": text, **({"tool_calls": [_CALL]} if called else {})}


def _ended(message: dict[str, Any], end: str, *, streamed: bool) -> httpx.Response:
    """A chat-completions answer of ``message`` that ends with ``end``."""
    body = {"id": "r", "created": 1, "model": "m"}
    if not streamed:
        choice = {"index": 0, "message": message, "finish_reason": end}
        return httpx.Response(200, json={**body, "object": "chat.completion", "choices": [choice], "usage": _USAGE})
    chunks = [
        {"choices": [{"index": 0, "delta": message, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": end}]},
        {"choices": [], "usage": _USAGE},
    ]
    lines = [json.dumps({**body, "object": "chat.completion.chunk", **chunk}) for chunk in chunks]
    text = "".join(f"data: {line}\n\n" for line in [*lines, "[DONE]"])
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


def _responding(*answers: tuple[dict[str, Any], str]) -> tuple[BaseChatModel, list[dict[str, Any]]]:
    """An OpenAI chat model whose server gives ``answers`` in turn, and the bodies it was sent."""
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        message, end = answers[len(sent) - 1]
        return _ended(message, end, streamed=bool(sent[-1].get("stream")))

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return models._build_llm("openai", model="m", api_key="k", http_async_client=client), sent


async def _loop(llm: BaseChatModel, ran: list[str] | None = None, **options: Any) -> ModelLoop:
    """The loop of ``llm`` over one tool, which notes each of its calls in ``ran``."""

    async def lookup(name: str, arguments: dict[str, Any]) -> str:
        if ran is not None:
            ran.append(name)
        return "found"

    tool = platform_tool_handle("lookup", "", lookup, {"type": "object", "properties": {"q": {"type": "string"}}})
    return await build_model_loop(llm, "openai", tools=[tool], instructions="", max_steps=5, **options)


async def _ran(loop: ModelLoop, *, streamed: bool) -> str:
    """The final text of a run of ``loop``."""
    if not streamed:
        return (await loop.run([HumanMessage("go")]))["messages"][-1].text
    return [event async for event in loop.stream([HumanMessage("go")])][-1].data["text"]


# --- an answer the provider ended in an error -------------------------------------------------


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "message",
    [_message(), _message("The first half."), _message(called=True)],
    ids=["empty", "half a text", "a tool call"],
)
async def test_an_answer_ended_in_an_error_fails_the_run_and_names_the_provider(
    message: dict[str, Any], streamed: bool
) -> None:
    llm, sent = _responding((message, "error"), (_message("done"), "stop"))
    ran: list[str] = []
    loop = await _loop(llm, ran, thread=LoopThread(InMemorySaver(), "t-1"))

    with pytest.raises(AnswerEndedInErrorError, match=r"^openai ended the model's answer in an error") as raised:
        await _ran(loop, streamed=streamed)

    assert ran == []
    assert len(sent) == 1
    assert [message.text for message in await loop.history()] == ["go"]
    assert loop.raised_by_model_request(raised.value)
    assert not loop.first_request_refused


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("end", ["stop", "length", "content_filter", "unheard_of"])
async def test_an_empty_answer_with_another_ending_is_the_answer(end: str, streamed: bool) -> None:
    llm, _ = _responding((_message(), end))
    assert await _ran(await _loop(llm), streamed=streamed) == ""


async def test_a_re_ask_of_the_structured_rail_ended_in_an_error_fails_the_run() -> None:
    llm, sent = _responding((_message("no JSON"), "stop"), (_message(), "error"))
    rail = structured_output_rail(llm, "openai", _SCHEMA, binds_tools=True, retries=3)

    with pytest.raises(AnswerEndedInErrorError):
        await _ran(await _loop(llm, rail=rail), streamed=False)

    assert len(sent) == 2


@pytest.fixture
def summarizing(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A loop's history is summarized before each request, all but its last message."""
    monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["summarization"]')
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_TRIGGER_TOKENS", "10")
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES", "1")
    caches = (context_overflow_settings, summarization_middleware_settings)
    for cached in caches:
        cached.cache_clear()
    yield
    for cached in caches:
        cached.cache_clear()


@pytest.mark.usefixtures("summarizing")
async def test_a_summary_ended_in_an_error_fails_the_run() -> None:
    # The library's summary step asks a failed summary three times.
    llm, sent = _responding(*[(_message("half"), "error")] * 3)
    history = [HumanMessage("a question " * 20), AIMessage("an answer " * 20), HumanMessage("go")]

    with pytest.raises(AnswerEndedInErrorError):
        await (await _loop(llm)).run(history)

    assert len(sent) == 3


@pytest.mark.parametrize(
    ("provider", "settings", "reply"),
    [
        (
            "mistral",
            {"base_url": "/v1"},
            {"choices": [{"index": 0, "message": _message(), "finish_reason": "error"}], "usage": _USAGE},
        ),
        (
            "xai",
            {"xai_api_base": "/v1"},
            {"id": "r", "object": "chat.completion", "created": 1, "model": "m"}
            | {"choices": [{"index": 0, "message": _message(), "finish_reason": "error"}], "usage": _USAGE},
        ),
        (
            "huggingface",
            {"base_url": ""},
            {"id": "r", "object": "chat.completion", "created": 1, "model": "m", "system_fingerprint": "f"}
            | {"choices": [{"index": 0, "message": _message(), "finish_reason": "error"}], "usage": _USAGE},
        ),
        (
            "openai",
            {"base_url": "/v1", "use_responses_api": True},
            {"id": "resp_1", "object": "response", "created_at": 1, "status": "failed", "model": "m", "output": []}
            | {"parallel_tool_calls": True, "tool_choice": "auto", "tools": []},
        ),
        (
            "google",
            {"base_url": ""},
            {"candidates": [{"content": {"role": "model", "parts": []}, "finishReason": "MALFORMED_RESPONSE"}]},
        ),
    ],
    ids=["mistral", "xai", "huggingface", "openai responses", "google"],
)
async def test_each_providers_own_word_for_an_error_ending_counts(
    provider: str, settings: dict[str, Any], reply: dict[str, Any]
) -> None:
    async with _serving(json.dumps(reply).encode()) as url:
        given = {name: url + value if isinstance(value, str) else value for name, value in settings.items()}
        llm = models._build_llm(provider, model="m", api_key="k", **given)
        with pytest.raises(AnswerEndedInErrorError, match=f"^{provider} ended the model's answer in an error$"):
            await llm.ainvoke("go")


# --- the figures of a request that ended in an error --------------------------------------------


@pytest.mark.parametrize("streamed", [False, True])
async def test_the_tokens_of_a_request_ended_in_an_error_are_counted(
    writer: OtelWriter, exporter: InMemorySpanExporter, streamed: bool
) -> None:
    llm, _ = _responding((_message("half"), "error"))
    usage = RunUsageCallbackHandler()
    config: Any = bind_run_trace({"callbacks": [usage, MonitoringCallbackHandler(writer, _CONTEXT)]}, None)

    with collect_dispatch_usage() as reported, pytest.raises(AnswerEndedInErrorError):
        await llm.ainvoke("go", config, stream=streamed)

    assert reported == [TokenUsage(input_tokens=3, output_tokens=7, total_tokens=10)]
    total = usage.total()
    assert (total["input_tokens"], total["output_tokens"], total["total_tokens"]) == (3, 7, 10)
    (span,) = finished_observations(writer, exporter)
    assert (span.input_tokens, span.output_tokens, span.total_tokens) == (3, 7, 10)
    assert [message["parts"] for message in span.output] == [[{"type": "text", "content": "half"}]]
    assert span.status_message == "openai ended the model's answer in an error"


class _serving:
    """A server that answers every request with ``pieces``, ``pause`` seconds before each but the first.

    With several pieces it is an event stream.
    """

    def __init__(self, *pieces: bytes, pause: float = 0, first: float = 0) -> None:
        self._pieces, self._pause, self._first = pieces, pause, first
        self.requests = 0

    async def __aenter__(self) -> str:
        self._server = await asyncio.start_server(self._answer, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def __aexit__(self, *_: object) -> None:
        self._server.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.requests += 1
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                (
                    int(line.split(b":")[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length")
                ),
                0,
            )
            await reader.readexactly(length)
            await asyncio.sleep(self._first)
            kind = b"text/event-stream" if len(self._pieces) > 1 else b"application/json"
            writer.write(b"HTTP/1.1 200 OK\r\nconnection: close\r\ncontent-type: " + kind + b"\r\n\r\n")
            for n, piece in enumerate(self._pieces):
                await asyncio.sleep(self._pause if n else 0)
                writer.write(piece)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client left, which is what these tests look for
        finally:
            writer.close()
