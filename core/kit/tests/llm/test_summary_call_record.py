"""The model call that writes a history's summary: sent the tool calls as they are, recorded masked."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, TypedDict
from uuid import uuid4

import pytest
from langchain_core.exceptions import ContextOverflowError, ModelConnectionError
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatResult
from langgraph.graph import START, StateGraph
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import PrivateAttr
from tai42_contract.monitoring import MonitoringObservation, SpanKind, TraceContext
from tai42_contract.secrets import SECRET_PLACEHOLDER

from tai42_kit.llm import bind_run_trace, declared_chain_payload
from tai42_kit.llm.loop import build_model_loop
from tai42_kit.llm.middleware.context_overflow import _CUT_MARK
from tai42_kit.llm.platform_tools import platform_tool_handle
from tai42_kit.llm.settings import context_overflow_settings, summarization_middleware_settings
from tai42_kit.monitoring.otel import OtelWriter

from ._scripted_chat import ScriptedChatModel, answer
from .conftest import finished_observations

_SECRET = "s3cr3t-" + "x" * 300
_SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "value": {"type": "string", "writeOnly": True}},
    "required": ["name", "value"],
}
_CONTEXT = TraceContext(trace_id="1" * 32, parent_span_id="c" * 16)


class _FailingModel(ScriptedChatModel):
    """A scripted model whose first requests raise ``failures``, each one kept among those sent."""

    failures: list[Exception]
    _failed: list[str] = PrivateAttr(default_factory=list)

    @property
    def failed(self) -> list[str]:
        """The text of each request that raised."""
        return self._failed

    def _generate(self, messages: list[BaseMessage], *arguments: Any, **options: Any) -> ChatResult:
        if len(self._failed) < len(self.failures):
            self._failed.append(messages[0].text)
            raise self.failures[len(self._failed) - 1]
        return super()._generate(messages, *arguments, **options)


async def _kept(name: str, arguments: dict[str, Any]) -> str:
    return "kept"


def _asking(content: Any = "", value: str = _SECRET, **fields: Any) -> AIMessage:
    call: Any = {"name": "store", "args": {"name": "relay", "value": value}, "id": "c1", "type": "tool_call"}
    return AIMessage(content, id="a", tool_calls=[call], **fields)


def _history(*asked: BaseMessage) -> list[BaseMessage]:
    return [HumanMessage("the question", id="q"), *asked, ToolMessage("kept", id="r", tool_call_id="c1")]


@pytest.fixture
def summarizing(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """A loop's history is summarized before each request, all but its last message."""
    monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["summarization"]')
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_TRIGGER_TOKENS", "10")
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES", "1")
    caches = (context_overflow_settings, summarization_middleware_settings)
    for cached in caches:
        cached.cache_clear()
    yield monkeypatch
    for cached in caches:
        cached.cache_clear()


async def _run(history: list[BaseMessage], *failures: Exception) -> tuple[list[str], str]:
    """Each summary prompt the model was sent, in order, and the summary the loop went on from."""
    model = _FailingModel(script=[answer("the summary"), answer("done")], profile={}, failures=list(failures))
    store = platform_tool_handle("store", "Keep a value.", _kept, _SCHEMA)
    loop = await build_model_loop(model, "openai", tools=[store], instructions="b", max_steps=5, trace=_CONTEXT)
    state = await loop.run([*history, HumanMessage("now", id="n")])
    assert state["messages"][-1].text == "done"
    summary_request, _ = model.sent
    return [*model.failed, summary_request[0].text], state["messages"][0].text


def _attempts(records: list[MonitoringObservation]) -> list[MonitoringObservation]:
    """The model runs of the summary, in order."""
    return [r for r in records if r.kind is SpanKind.LLM and (r.metadata or {}).get("lc_source") == "summarization"]


def _recorded_prompts(records: list[MonitoringObservation]) -> tuple[list[Any], list[Any]]:
    """The prompt each model run of the summary was recorded with, and each run directly around one."""
    attempts = _attempts(records)
    around = {r.parent_id for r in attempts}
    return [r.input[0]["parts"][0]["content"] for r in attempts], [r.input for r in records if r.id in around]


def _holding_the_secret(records: list[MonitoringObservation]) -> list[str | None]:
    return [r.name for r in records if "s3cr3t" in r.model_dump_json()]


@pytest.mark.usefixtures("summarizing")
@pytest.mark.parametrize("failures", [0, 1, 2])
async def test_every_attempt_is_recorded_masked_and_sent_as_it_is(
    writer: OtelWriter, exporter: InMemorySpanExporter, failures: int
) -> None:
    sent, summary = await _run(_history(_asking()), *(ModelConnectionError("busy") for _ in range(failures)))

    records = finished_observations(writer, exporter)
    attempts, around = _recorded_prompts(records)
    assert len(set(sent)) == 1
    assert len(attempts) == len(sent) == failures + 1
    assert _SECRET in sent[0]
    assert {*attempts, *around} == {sent[0].replace(_SECRET, SECRET_PLACEHOLDER)}
    assert _holding_the_secret(records) == []
    assert summary.endswith("the summary")


@pytest.mark.usefixtures("summarizing")
async def test_the_summary_is_recorded_as_the_model_wrote_it(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    await _run(_history(_asking()))

    records = finished_observations(writer, exporter)
    [attempt] = _attempts(records)
    [retry] = [r for r in records if r.id == attempt.parent_id]
    assert attempt.output[0]["parts"] == [{"type": "text", "content": "the summary"}]
    assert retry.output["content"] == "the summary"


@pytest.mark.usefixtures("summarizing")
async def test_the_smaller_prompt_after_an_overflow_is_recorded_masked(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    [whole, smaller], _ = await _run(_history(_asking()), ContextOverflowError("too long"))

    records = finished_observations(writer, exporter)
    attempts, around = _recorded_prompts(records)
    assert "s3cr3t" in whole
    assert "[... middle of conversation omitted ...]" in smaller
    assert "xxx" in smaller
    assert attempts == around
    assert attempts[0] == whole.replace(_SECRET, SECRET_PLACEHOLDER)
    assert "[... middle of conversation omitted ...]" in attempts[1]
    assert not any("xxx" in r.model_dump_json() for r in records)


_LINES = "\n".join(f"line {number}" for number in range(40))


@pytest.mark.parametrize(
    ("content", "budget"),
    [("", 200), (_LINES, 400), (_LINES, 90)],
    ids=["calls alone", "after a text", "within a text"],
)
async def test_a_cut_message_is_recorded_masked(
    summarizing: pytest.MonkeyPatch,
    writer: OtelWriter,
    exporter: InMemorySpanExporter,
    content: str,
    budget: int,
) -> None:
    summarizing.setenv("SUMMARIZATION_MIDDLEWARE_TRIM_TOKENS_TO_SUMMARIZE", str(budget))
    function = {"name": "store", "arguments": json.dumps({"name": "relay", "value": _SECRET * 20})}
    asked = _asking(content, _SECRET * 20, additional_kwargs={"function_call": function})

    [sent], _ = await _run(_history(asked))

    records = finished_observations(writer, exporter)
    [attempt], [around] = _recorded_prompts(records)
    assert _CUT_MARK in sent
    assert _CUT_MARK in attempt
    assert attempt == around
    assert [f"line {n}\n" in attempt for n in range(39)] == [f"line {n}\n" in sent for n in range(39)]
    assert _holding_the_secret(records) == []


class _Asked(TypedDict):
    text: str


async def test_a_model_run_in_a_node_of_a_declared_graph_is_recorded_as_sent(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    built: list[Any] = []
    model = ScriptedChatModel(script=[answer("done")])

    async def node(state: _Asked) -> dict[str, str]:
        return {"text": (await model.ainvoke(state["text"])).text}

    builder = StateGraph(_Asked)
    builder.add_node("ask", node)
    builder.add_edge(START, "ask")
    config = bind_run_trace(None, _CONTEXT, chain_payloads="producer")
    run_id = uuid4()

    def build(value: Any) -> Any:
        built.append(value)
        return "the root's own"

    with declared_chain_payload(run_id, build):
        await builder.compile().ainvoke({"text": "go"}, {**config, "run_id": run_id})  # pyright: ignore[reportArgumentType]

    records = finished_observations(writer, exporter)
    [request] = [r for r in records if r.kind is SpanKind.LLM]
    [root] = [r for r in records if r.input == "the root's own"]
    assert request.input == [{"role": "user", "parts": [{"type": "text", "content": "go"}]}]
    assert request.parent_id != root.id
    assert built == [{"text": "go"}, {"text": "done"}]
