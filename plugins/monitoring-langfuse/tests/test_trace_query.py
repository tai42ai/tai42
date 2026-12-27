"""The run reads: ``get_trace`` and ``get_observation``."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from tai42_contract.monitoring import (
    MonitoringError,
    MonitoringObservation,
    ObservationNotFoundError,
    SpanKind,
    TraceNotFoundError,
)

from tai42_monitoring_langfuse import trace_query
from tai42_monitoring_langfuse.filters import string_clause
from tai42_monitoring_langfuse.observation_query import EXPAND_METADATA, ObservationRow, record_fields

from ._fake_langfuse import FakeLangfuse

T0 = datetime(2026, 1, 1, 10, tzinfo=UTC)
_LONG_METADATA = json.dumps({"k": "x" * 600})
_LONG_TIMING = json.dumps({"phases": ["p" * 40] * 8})


def _tool_run(fake: FakeLangfuse) -> None:
    fake.run(
        "t1",
        T0,
        seconds=2,
        tags=["a", "b"],
        trace_name="run",
        input='{"q": 1}',
        output="hello",
        metadata={
            "attributes.tai42.span.kind": "CHAIN",
            "attributes.tai42.metadata": '{"stage": "entry"}',
            "resourceAttributes.service.name": "tai42",
            "scope.name": "tai42",
            "scope.attributes.x": "y",
            "team": "blue",
        },
    )
    fake.add(
        id="tool",
        trace_id="t1",
        parent_id="t1-root",
        type="TOOL",
        name="echo",
        start=T0 + timedelta(milliseconds=5),
        end=T0 + timedelta(seconds=1),
        input='{"a": 1}',
        output="done",
        metadata={
            "attributes.tai42.metadata": _LONG_METADATA,
            "attributes.tai42.step_role": '"tool-call"',
            "attributes.tai42.timing": _LONG_TIMING,
        },
    )
    fake.add(
        id="llm",
        trace_id="t1",
        parent_id="t1-root",
        type="GENERATION",
        start=T0 + timedelta(milliseconds=10),
        level="ERROR",
        status_message="boom",
        model="m-1",
        usage={"input": 3, "output": 4, "total": 7},
        total_cost=0.25,
    )


async def test_get_trace_maps_every_observation(fake, reader):
    _tool_run(fake)
    trace = await reader.get_trace("t1")
    assert trace.id == "t1"
    assert trace.timestamp == T0
    assert trace.tags == ["a", "b"]
    assert trace.input == {"q": 1}
    assert trace.output == "hello"
    assert trace.metadata == {"team": "blue"}
    assert trace.total_cost == 0.25
    assert [o.id for o in trace.observations] == ["t1-root", "tool", "llm"]
    root, tool, llm = trace.observations
    assert root.parent_id is None
    assert root.metadata == {"stage": "entry"}
    assert root.kind is SpanKind.CHAIN
    assert tool.kind is SpanKind.TOOL
    assert tool.input == {"a": 1}
    assert tool.output == "done"
    assert llm.kind is SpanKind.LLM
    assert llm.level == "ERROR"
    assert llm.status_message == "boom"
    assert llm.model == "m-1"
    assert (llm.input_tokens, llm.output_tokens, llm.total_tokens) == (3, 4, 7)


async def test_get_trace_decodes_the_payloads_off_the_event_loop(fake, reader, monkeypatch):
    _tool_run(fake)
    decode, threads = trace_query.decode_payload, set[int]()

    def recorded(value: Any) -> Any:
        threads.add(threading.get_ident())
        return decode(value)

    monkeypatch.setattr(trace_query, "decode_payload", recorded)
    trace = await reader.get_trace("t1")
    assert [o.input for o in trace.observations] == [{"q": 1}, {"a": 1}, None]
    assert threads
    assert threading.get_ident() not in threads


async def test_assemble_releases_each_row_as_it_is_mapped(fake, reader, monkeypatch):
    _tool_run(fake)
    expected = await reader.get_trace("t1")
    traces = reader._traces
    rows = await traces._walk_all(
        await traces._active_client(),
        fields=record_fields(with_payloads=True),
        clauses=[string_clause("traceId", "t1")],
        expand_metadata=True,
    )
    map_observation, rows_held = traces._map_observation, list[int]()

    def recorded(row: ObservationRow) -> MonitoringObservation:
        rows_held.append(len(rows))
        return map_observation(row)

    monkeypatch.setattr(traces, "_map_observation", recorded)
    assert traces._assemble("t1", rows) == expected
    assert rows_held == [2, 1, 0]
    assert rows == []


async def test_get_trace_without_payloads_asks_for_none_and_differs_in_them_alone(fake, reader):
    _tool_run(fake)
    full = await reader.get_trace("t1")
    trace = await reader.get_trace("t1", with_payloads=False)
    asked_full, asked = fake.calls_of("observations")
    assert asked["fields"] == "core,basic,metadata,model,usage,trace_context"
    assert asked_full["fields"] == "core,basic,metadata,model,usage,trace_context,io"
    assert {k: v for k, v in asked.items() if k != "fields"} == {k: v for k, v in asked_full.items() if k != "fields"}
    none = {"input": None, "output": None}
    assert trace == full.model_copy(
        update={**none, "observations": [o.model_copy(update=none) for o in full.observations]}
    )


async def test_get_observation_asks_for_the_payloads(fake, reader):
    _tool_run(fake)
    observation = await reader.get_observation("t1", "tool")
    assert (observation.input, observation.output) == ({"a": 1}, "done")
    assert [kw["fields"] for kw in fake.calls_of("observations")] == [
        "core,basic,metadata,model,usage,trace_context,io"
    ]


async def test_a_root_without_attribution_metadata_gives_a_trace_without_metadata(fake, reader):
    fake.run(
        "t1",
        T0,
        metadata={
            "attributes.tai42.metadata": '{"stage": "entry"}',
            "resourceAttributes.service.name": "tai42",
            "scope.name": "tai42",
        },
    )
    trace = await reader.get_trace("t1")
    assert trace.metadata is None


async def test_get_trace_reads_long_producer_metadata_whole(fake, reader):
    _tool_run(fake)
    trace = await reader.get_trace("t1")
    tool = next(o for o in trace.observations if o.id == "tool")
    assert tool.metadata == {
        "k": "x" * 600,
        "tai42.step_role": "tool-call",
        "tai42.timing": json.loads(_LONG_TIMING),
    }
    assert all(kw["expandMetadata"] == EXPAND_METADATA for kw in fake.calls_of("observations"))


async def test_get_trace_scopes_only_by_the_trace_id(fake, reader):
    _tool_run(fake)
    await reader.get_trace("t1")
    assert fake.filters_sent() == [[{"column": "traceId", "operator": "=", "value": "t1", "type": "string"}]]


async def test_get_trace_with_no_rows_is_not_found(fake, reader):
    with pytest.raises(TraceNotFoundError, match="t-missing"):
        await reader.get_trace("t-missing")


async def test_get_trace_failure_propagates(fake, reader):
    timeout = httpx.ReadTimeout("read timed out")
    fake.fail(timeout)
    with pytest.raises(MonitoringError, match="GET /api/public/v2/observations") as caught:
        await reader.get_trace("t1")
    assert type(caught.value) is MonitoringError
    assert caught.value.__cause__ is timeout


async def test_get_trace_without_a_root_reads_the_earliest_start(fake, reader):
    fake.add(id="late", trace_id="t1", parent_id="gone", start=T0 + timedelta(seconds=3))
    fake.add(id="early", trace_id="t1", parent_id="gone", start=T0)
    trace = await reader.get_trace("t1")
    assert trace.timestamp == T0
    assert trace.tags == []
    assert trace.total_cost is None


async def test_get_observation_sends_only_the_filter(fake, reader):
    _tool_run(fake)
    observation = await reader.get_observation("t1", "tool")
    assert observation.id == "tool"
    assert observation.metadata is not None
    assert observation.metadata["k"] == "x" * 600
    assert fake.filters_sent() == [
        [
            {"column": "traceId", "operator": "=", "value": "t1", "type": "string"},
            {"column": "id", "operator": "=", "value": "tool", "type": "string"},
        ]
    ]


async def test_get_observation_absent_is_observation_not_found(fake, reader):
    _tool_run(fake)
    with pytest.raises(ObservationNotFoundError, match="nope"):
        await reader.get_observation("t1", "nope")


async def test_get_observation_of_an_absent_trace_is_trace_not_found(fake, reader):
    with pytest.raises(TraceNotFoundError, match="t-missing"):
        await reader.get_observation("t-missing", "tool")


async def test_get_observation_failure_propagates(fake, reader):
    timeout = httpx.ReadTimeout("read timed out")
    fake.fail(timeout)
    with pytest.raises(MonitoringError, match="GET /api/public/v2/observations") as caught:
        await reader.get_observation("t1", "tool")
    assert type(caught.value) is MonitoringError
    assert caught.value.__cause__ is timeout


async def test_rows_out_of_start_order_fail_loudly(fake, reader):
    fake.add(id="first", trace_id="t1", start=T0)
    fake.add(id="second", trace_id="t1", start=T0 + timedelta(seconds=1))
    fake.out_of_order = True
    with pytest.raises(MonitoringError, match="out of startTime order"):
        await reader.get_trace("t1")


def _page(cursor: str | None) -> httpx.Response:
    return httpx.Response(200, json={"data": [], "meta": {} if cursor is None else {"cursor": cursor}})


async def test_get_observation_follows_the_cursor_past_an_empty_page(fake, reader):
    _tool_run(fake)
    fake.fail(_page("0"))
    observation = await reader.get_observation("t1", "llm")
    assert observation.id == "llm"
    assert [params.get("cursor") for params in fake.calls_of("observations")] == [None, "0"]


async def test_get_observation_finds_the_trace_past_an_empty_page(fake, reader):
    _tool_run(fake)
    fake.fail(_page(None), _page("0"))
    with pytest.raises(ObservationNotFoundError):
        await reader.get_observation("t1", "nope")
    assert [params["limit"] for params in fake.calls_of("observations")] == ["1000", "1", "1"]
