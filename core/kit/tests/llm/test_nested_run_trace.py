"""A loop run inside a tool of another loop: each model call recorded once, the inner loop's beside the tool's."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import interrupt
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.platform_tools import platform_tool_handle
from tai42_kit.monitoring import open_run_trace, resolve_trace_context
from tai42_kit.monitoring.otel import OtelWriter
from tai42_kit.monitoring.testing import span_to_observation

from ..bound_monitoring import bound_monitoring_writer  # noqa: TID252 shared across the suite's packages
from ._scripted_chat import ScriptedChatModel, answer

# The names of the records above a model call of a loop, the nearest first.
_OF_A_LOOP = ["model", "LangGraph", "run"]


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch, exporter: InMemorySpanExporter) -> Iterator[OtelWriter]:
    monkeypatch.setenv("OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED", "true")
    w = OtelWriter(exporter=exporter)
    with bound_monitoring_writer(w):
        yield w
    w.shutdown()


def _model(*script: Any) -> ScriptedChatModel:
    return ScriptedChatModel(script=list(script), profile={})


async def _loop(model: ScriptedChatModel, tools: Any = (), thread: LoopThread | None = None) -> ModelLoop:
    return await build_model_loop(
        model, "anthropic", tools=tools, instructions="b", max_steps=5, thread=thread, trace=resolve_trace_context()
    )


def _calls(*names: str) -> Any:
    return answer(tool_calls=[{"name": n, "args": {}, "id": f"c-{n}", "type": "tool_call"} for n in names])


def _records(writer: OtelWriter, exporter: InMemorySpanExporter) -> list[Any]:
    writer.flush()
    return [span_to_observation(span) for span in exporter.get_finished_spans()]


def _above(records: list[Any], record: Any) -> list[str]:
    """The names of the records above ``record``, the nearest first."""
    by_id = {r.id: r for r in records}
    names: list[str] = []
    while record.parent_id in by_id:
        record = by_id[record.parent_id]
        names.append(record.name)
    return names


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("levels", [2, 3])
async def test_each_model_call_of_nested_loops_is_recorded_once(
    writer: OtelWriter, exporter: InMemorySpanExporter, levels: int, stored: bool
) -> None:
    saver = InMemorySaver()

    async def run_level(level: int) -> str:
        async def nested(name: str, arguments: dict[str, Any]) -> str:
            return await run_level(level + 1)

        thread = LoopThread(saver, f"t{level}") if stored else None
        if level == levels:
            loop = await _loop(_model(answer("deep", usage=(100, level))), thread=thread)
        else:
            tool = platform_tool_handle(f"tool_{level}", "n", nested, {"type": "object"})
            script = [_calls(f"tool_{level}"), answer("done", usage=(100, level))]
            loop = await _loop(_model(*script), [tool], thread)
        return (await loop.run([HumanMessage("go")]))["messages"][-1].text

    with open_run_trace(input_="x"):
        await run_level(1)

    records = _records(writer, exporter)
    calls = [r for r in records if r.kind == "LLM"]
    assert len(calls) == 2 * levels - 1
    assert sorted(r.output_tokens for r in calls if r.input_tokens == 100) == list(range(1, levels + 1))
    assert [_above(records, r) for r in calls] == [_OF_A_LOOP] * len(calls)


async def test_a_tools_own_model_call_beside_its_loop_stays_recorded_under_the_tool(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    async def nested(name: str, arguments: dict[str, Any]) -> str:
        await (await _loop(_model(answer("inner", usage=(100, 1))))).run([HumanMessage("private")])
        return (await _model(answer("own", usage=(100, 2))).ainvoke("hi")).text

    with open_run_trace(input_="x"):
        tools = [platform_tool_handle(n, "n", nested, {"type": "object"}) for n in ("tool_a", "tool_b")]
        await (await _loop(_model(_calls("tool_a", "tool_b"), answer("done")), tools)).run([HumanMessage("go")])

    records = _records(writer, exporter)
    calls = [r for r in records if r.kind == "LLM" and r.input_tokens == 100]
    assert sorted((r.output_tokens, _above(records, r)) for r in calls) == [
        (1, _OF_A_LOOP),
        (1, _OF_A_LOOP),
        (2, ["tool_a", "tools", "LangGraph", "run"]),
        (2, ["tool_b", "tools", "LangGraph", "run"]),
    ]


async def test_a_nested_run_that_pauses_and_resumes_is_recorded_once(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    saver = InMemorySaver()
    inner_model = _model(_calls("ask"), answer("inner"))
    outer_model = _model(_calls("tool_a"), answer("outer"))

    async def ask(name: str, arguments: dict[str, Any]) -> str:
        return interrupt("which?")

    async def nested(name: str, arguments: dict[str, Any]) -> str:
        inner = await _loop(
            inner_model, [platform_tool_handle("ask", "n", ask, {"type": "object"})], LoopThread(saver, "inner")
        )
        if not await inner.history():
            assert (await inner.run([HumanMessage("private")]))["__interrupt__"]
        return (await inner.run(resume=interrupt("which?")))["messages"][-1].text

    async def drive(*messages: HumanMessage, resume: Any = None) -> dict[str, Any]:
        with open_run_trace(input_="x"):
            tools = [platform_tool_handle("tool_a", "n", nested, {"type": "object"})]
            return await (await _loop(outer_model, tools, LoopThread(saver, "outer"))).run(messages, resume=resume)

    assert (await drive(HumanMessage("go")))["__interrupt__"]
    assert (await drive(resume="this one"))["messages"][-1].text == "outer"

    records = _records(writer, exporter)
    calls = [r for r in records if r.kind == "LLM"]
    assert len(calls) == len(inner_model.sent) + len(outer_model.sent) == 4
    assert [_above(records, r) for r in calls] == [_OF_A_LOOP] * 4
    # Its one call stands once in the drive that paused and once in the one that resumed it.
    assert [_above(records, r) for r in records if r.name == "ask"] == [["tools", "LangGraph", "run"]] * 2
