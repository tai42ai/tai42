"""A model's tool calls in the records of a loop: each secret the tool's schema marks is the placeholder."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Annotated, Any
from uuid import uuid4

import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.messages.tool import ToolCallChunk
from langchain_core.output_parsers.openai_tools import parse_tool_call
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel, Field
from tai42_contract.monitoring import MonitoringObservation, SpanKind, TraceContext
from tai42_contract.secrets import SECRET_PLACEHOLDER, mask_secrets

from tai42_kit.llm.loop import LoopThread, build_model_loop
from tai42_kit.llm.monitoring_callbacks import MonitoringCallbackHandler
from tai42_kit.llm.platform_tools import platform_tool_handle
from tai42_kit.llm.recorded_calls import RecordedToolCalls
from tai42_kit.monitoring import encode_payload, is_payload_ref, resolve_refs
from tai42_kit.monitoring.otel import OtelWriter
from tai42_kit.monitoring.testing import InMemoryOtelReader

from ._scripted_chat import ScriptedChatModel, StreamingScriptedChatModel, answer
from .conftest import finished_observations

_SECRET = "s3cr3t-" + "x" * 300
_ARGUMENTS = {"name": "relay", "value": _SECRET}
_BROKEN = '{"name": "relay", "value": "s3cr3t'
_RECORDED = {"name": "relay", "value": SECRET_PLACEHOLDER}
_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "value": {"type": "string", "format": "password", "writeOnly": True},
    },
    "required": ["name", "value"],
}
_PLAIN_SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}, "value": {"type": "string"}}}
_CONTEXT = TraceContext(trace_id="1" * 32, parent_span_id="c" * 16)


class _Received:
    """What the tool behind each handle was called with."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return "kept"


def _store(received: _Received | None = None, schema: dict[str, Any] = _SCHEMA) -> Any:
    return platform_tool_handle("store", "Keep a value.", received or _Received(), schema)


def _broken_error(tool_name: str) -> str:
    """What the library says of a call of ``tool_name`` whose arguments are ``_BROKEN``."""
    function = {"name": tool_name, "arguments": _BROKEN}
    with pytest.raises(OutputParserException) as raised:
        parse_tool_call({"id": "c1", "type": "function", "function": function})
    return str(raised.value)


def _call(call_id: str = "c1", tool_name: str = "store") -> Any:
    return {"name": tool_name, "args": dict(_ARGUMENTS), "id": call_id, "type": "tool_call"}


def _openai_answer(call_id: str = "c1") -> AIMessage:
    function = {"name": "store", "arguments": json.dumps(_ARGUMENTS)}
    message = answer(tool_calls=[_call(call_id)])
    message.additional_kwargs["tool_calls"] = [{"id": call_id, "type": "function", "function": function}]
    return message


def _anthropic_answer(call_id: str = "c1") -> AIMessage:
    message = answer(tool_calls=[_call(call_id)])
    message.content = [
        {"type": "text", "text": "Keeping it."},
        {"type": "tool_use", "id": call_id, "name": "store", "input": dict(_ARGUMENTS)},
    ]
    return message


def _holds_the_secret(record: MonitoringObservation) -> bool:
    return _SECRET in record.model_dump_json()


def _masked(value: Any) -> Any:
    return mask_secrets(RecordedToolCalls([_store()]).within(value))


# --- each form a call takes ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "recorded"),
    [
        (_call(), {**_call(), "args": _RECORDED}),
        (
            {"type": "tool_use", "id": "c1", "name": "store", "input": {}, "partial_json": json.dumps(_ARGUMENTS)},
            {"type": "tool_use", "id": "c1", "name": "store", "input": {}, "partial_json": json.dumps(_RECORDED)},
        ),
        (
            {"id": "c1", "type": "function", "function": {"name": "store", "arguments": json.dumps(_ARGUMENTS)}},
            {"id": "c1", "type": "function", "function": {"name": "store", "arguments": json.dumps(_RECORDED)}},
        ),
        (
            {"type": "invalid_tool_call", "id": "c1", "name": "store", "args": '{"value": "s3cr', "error": None},
            {"type": "invalid_tool_call", "id": "c1", "name": "store", "args": SECRET_PLACEHOLDER, "error": None},
        ),
        (
            {"type": "invalid_tool_call", "id": "c1", "name": "store", "args": None, "error": None},
            {"type": "invalid_tool_call", "id": "c1", "name": "store", "args": None, "error": None},
        ),
        (
            {
                "type": "invalid_tool_call",
                "id": "c1",
                "name": "store",
                "args": _BROKEN,
                "error": _broken_error("store"),
            },
            {
                "type": "invalid_tool_call",
                "id": "c1",
                "name": "store",
                "args": SECRET_PLACEHOLDER,
                "error": SECRET_PLACEHOLDER,
            },
        ),
    ],
    ids=["tool-call", "streamed-block", "function", "cut-text", "no-arguments", "error-text"],
)
def test_a_call_is_recorded_with_its_secret_as_the_placeholder(call: dict[str, Any], recorded: dict[str, Any]) -> None:
    assert _masked([call]) == [recorded]


def test_a_call_of_a_tool_the_run_does_not_hold_and_a_value_that_is_no_call_are_themselves_the_answer() -> None:
    calls = RecordedToolCalls([_store()])
    for value in (_call(tool_name="other"), {"name": "store", "note": "n"}, answer("hello"), HumanMessage(_SECRET)):
        assert calls.within([value])[0] is value


def test_a_broken_call_of_a_tool_that_marks_nothing_keeps_its_error_text() -> None:
    call = {"type": "invalid_tool_call", "id": "c1", "name": "note", "args": _BROKEN, "error": _broken_error("note")}
    note = platform_tool_handle("note", "Keep a note.", _Received(), _PLAIN_SCHEMA)

    assert _BROKEN in call["error"]
    assert RecordedToolCalls([_store(), note]).within([call])[0] is call


def test_a_message_is_copied_and_what_it_was_stays() -> None:
    message = _openai_answer()
    recorded = RecordedToolCalls([_store()]).within(message)

    assert recorded is not message
    assert _SECRET not in encode_payload(recorded)
    assert message.tool_calls[0]["args"] == _ARGUMENTS
    assert json.loads(message.additional_kwargs["tool_calls"][0]["function"]["arguments"]) == _ARGUMENTS


def test_a_streamed_answer_holds_no_secret_in_any_of_its_forms() -> None:
    text = json.dumps(_ARGUMENTS)
    chunks = [ToolCallChunk(name="store", args=text, id="c1", index=0, type="tool_call_chunk")]
    message = AIMessageChunk(content="", tool_call_chunks=chunks)

    recorded = json.loads(encode_payload(RecordedToolCalls([_store()]).within(message)))

    assert message.tool_calls[0]["args"] == _ARGUMENTS
    assert recorded["tool_calls"][0]["args"] == _RECORDED
    assert json.loads(recorded["tool_call_chunks"][0]["args"]) == _RECORDED


def test_the_schema_of_a_tool_that_holds_a_model_is_read() -> None:
    class Arguments(BaseModel):
        name: str
        value: Annotated[str, Field(json_schema_extra={"writeOnly": True})]

    keep = StructuredTool.from_function(
        lambda name, value: name + value, name="keep", description="Keep.", args_schema=Arguments
    )

    assert mask_secrets(RecordedToolCalls([keep]).arguments("keep", _ARGUMENTS)) == _RECORDED


# --- the records of a loop ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model_type", "asking"),
    [
        (ScriptedChatModel, _openai_answer),
        (ScriptedChatModel, _anthropic_answer),
        (StreamingScriptedChatModel, _openai_answer),
    ],
)
async def test_no_record_of_a_loop_holds_the_secret_and_the_tool_and_the_model_are_given_it(
    writer: OtelWriter, exporter: InMemorySpanExporter, model_type: type[ScriptedChatModel], asking: Any
) -> None:
    model = model_type(script=[asking("c1"), asking("c2"), answer("done")], profile={})
    received = _Received()
    loop = await build_model_loop(
        model, "openai", tools=[_store(received)], instructions="b", max_steps=5, trace=_CONTEXT
    )

    if model_type is StreamingScriptedChatModel:
        assert [event async for event in loop.stream([HumanMessage("go")])]
    else:
        await loop.run([HumanMessage("go")])

    records = finished_observations(writer, exporter)
    assert [r.name for r in records if _holds_the_secret(r)] == []
    assert [r.input for r in records if r.kind is SpanKind.TOOL] == [_RECORDED, _RECORDED]
    requests = sorted((r for r in records if r.kind is SpanKind.LLM), key=lambda r: len(r.input))
    calls = [part for m in requests[-1].input for part in m["parts"] if part["type"] == "tool_call"]
    assert [call["arguments"] for call in calls] == [_RECORDED, _RECORDED]
    assert received.calls == [("store", _ARGUMENTS)] * 2
    sent = [m for m in model.sent[-1] if isinstance(m, AIMessage)]
    assert [m.tool_calls[0]["args"] for m in sent] == [_ARGUMENTS] * 2


async def test_a_message_the_thread_already_held_is_recorded_without_its_secret(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    thread = LoopThread(InMemorySaver(), "t")

    async def run(script: list[AIMessage], text: str) -> Any:
        model = ScriptedChatModel(script=script, profile={})
        loop = await build_model_loop(
            model, "openai", tools=[_store()], instructions="b", max_steps=5, thread=thread, trace=_CONTEXT
        )
        await loop.run([HumanMessage(text)])
        return loop

    await run([_openai_answer(), answer("done")], "go")
    writer.flush()
    exporter.clear()
    loop = await run([answer("again")], "more")

    records = finished_observations(writer, exporter)
    assert any(SECRET_PLACEHOLDER in r.model_dump_json() for r in records if r.kind is SpanKind.CHAIN)
    assert [r.name for r in records if _holds_the_secret(r)] == []
    held = [m for m in await loop.history() if isinstance(m, AIMessage) and m.tool_calls]
    assert held[0].tool_calls[0]["args"] == _ARGUMENTS


async def test_a_call_whose_schema_marks_nothing_is_recorded_as_given(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    model = ScriptedChatModel(script=[_openai_answer(), answer("done")], profile={})
    loop = await build_model_loop(
        model, "openai", tools=[_store(schema=_PLAIN_SCHEMA)], instructions="b", max_steps=5, trace=_CONTEXT
    )
    await loop.run([HumanMessage("go")])

    assert [r.input for r in finished_observations(writer, exporter) if r.kind is SpanKind.TOOL] == [_ARGUMENTS]


def test_a_tool_run_with_a_name_of_its_own_is_read_by_the_tools_name(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    handler = MonitoringCallbackHandler(writer, _CONTEXT, tool_calls=RecordedToolCalls([_store()]))
    run_id = uuid4()
    handler.on_tool_start({"name": "store"}, "", run_id=run_id, inputs=dict(_ARGUMENTS), name="keeping")
    handler.on_tool_end("kept", run_id=run_id)

    [record] = finished_observations(writer, exporter)
    assert (record.name, record.input) == ("keeping", _RECORDED)


# --- references -----------------------------------------------------------------------------------


async def _chain_inputs(
    writer: OtelWriter, exporter: InMemorySpanExporter, *steps: Callable[[], Any]
) -> tuple[list[Any], list[Any]]:
    """What a chain run given each step's value in turn records: as written, and with its references resolved."""
    handler = MonitoringCallbackHandler(writer, _CONTEXT, tool_calls=RecordedToolCalls([_store()]))
    root = uuid4()
    handler.on_chain_start({}, None, run_id=root, name="root")
    for index, step in enumerate(steps):
        run_id = uuid4()
        handler.on_chain_start({}, step(), run_id=run_id, parent_run_id=root, name=f"step-{index}")
        handler.on_chain_end(None, run_id=run_id, parent_run_id=root)
    handler.on_chain_end(None, run_id=root)
    by_name = {record.name: record.input for record in finished_observations(writer, exporter)}
    written = [by_name[f"step-{index}"] for index in range(len(steps))]
    reader = InMemoryOtelReader(exporter)
    return written, [await resolve_refs(value, reader, trace_id="1" * 32) for value in written]


@pytest.mark.parametrize("held", [_openai_answer(), _call()], ids=["message", "call"])
async def test_a_value_recorded_again_is_a_reference_to_its_recorded_form(
    writer: OtelWriter, exporter: InMemorySpanExporter, held: Any
) -> None:
    written, resolved = await _chain_inputs(writer, exporter, lambda: [held], lambda: [held])

    assert is_payload_ref(written[1][0])
    assert resolved[1] == resolved[0] == json.loads(encode_payload(_masked([held])))


async def test_a_message_and_a_call_changed_since_their_record_are_written_without_the_secret(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    message, call = _openai_answer(), _call()

    def changed() -> list[Any]:
        message.tool_calls = [_call("c1"), _call("c2")]
        call["id"] = "c3"
        return [message, call]

    written, resolved = await _chain_inputs(writer, exporter, lambda: [message, call], changed)

    assert _SECRET not in json.dumps([written, resolved])
    assert is_payload_ref(written[1][0]["additional_kwargs"])
    assert [held["args"] for held in resolved[1][0]["tool_calls"]] == [_RECORDED, _RECORDED]
    assert resolved[1][1] == {**call, "args": _RECORDED}


async def test_a_call_below_the_walk_is_written_without_the_secret(
    writer: OtelWriter, exporter: InMemorySpanExporter
) -> None:
    value = {"a": {"b": {"c": {"d": {"e": [_openai_answer(), _call()]}}}}}
    _, resolved = await _chain_inputs(writer, exporter, lambda: value)

    assert resolved[0]["a"]["b"]["c"]["d"]["e"][1]["args"] == _RECORDED
    assert _SECRET not in json.dumps(resolved)
