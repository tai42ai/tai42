"""The real ``tai42-monitoring-langfuse`` plugin against the compose-provided
self-hosted Langfuse. Opt-in: collects only with ``TAI_E2E_MONITORING=1`` (the
compose ``monitoring`` profile up); skipped at collection otherwise."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.runs_index import listed
from tai42_e2e.stack import TaiStack

# The monitoring stack runs no backend worker; skip this module on non-default
# backend legs (they exercise no backend seam).
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:monitoring:langfuse",
        "helper:langfuse-server",
        "setting:LANGFUSE_HOST=compose-langfuse",
    ),
]


def _run_window_start() -> str:
    """The instant a test's own runs start at or after, whole seconds (rounding down
    only widens the window), as the runs list's ``from`` bound."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


async def _marked_run(api: ApiClient, marker: str, since: str) -> dict:
    """The runs-index row of the test's OWN run whose trace the backend serves back: a row
    started at or after ``since`` whose trace's input carries ``marker``.

    The runs are listed from the runs index (``from`` narrows it to the test's window); each
    row's ``traceId`` is the key to its trace, which the backend ingests with a delay, so the
    marker, which only this test's calls carry in their input, picks its own trace among
    them. A trace that never arrives within the deadline fails naming the marker."""

    async def marked_row() -> dict | None:
        for row in await listed(api, **{"from": since, "page_size": 100}):
            trace_id = row.get("traceId")
            if not trace_id:
                continue
            try:
                detail = await api.get(f"/api/observability/runs/{trace_id}/trace")
            except Exception:
                continue
            if marker in json.dumps(detail.get("input")):
                return row
        return None

    return await wait_for_async(
        marked_row,
        deadline=60.0,
        message=f"no run started since {since} served back a trace whose input carries {marker!r}",
    )


@pytest.mark.needs("probe-tools")
async def test_tool_run_spans_reach_langfuse_and_serve_back(
    monitoring_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    payload = uniq("trace")
    since = _run_window_start()
    async with monitoring_stack.mcp() as mcp:
        # Each call is an outermost dispatch: its runs-index row names the trace its run
        # span roots, under which the retry-armed probe's ``tool-attempt`` TOOL span nests.
        # The probe fails no call, so each call is one attempt.
        for _ in range(3):
            await mcp.call_tool("e2e_fail_until_retried", {"key": payload, "failures": 0})

    api = monitoring_stack.api()

    # READ side: the trace routes source from the registered monitoring backend's reader,
    # so serving this call's own trace (its payload in the input) through its runs-index
    # row proves the Langfuse reader end to end.
    row = await _marked_run(api, payload, since)
    assert row["kind"] == "tool"
    assert row["door"] == "mcp"

    # DETAIL leg: the body door (get_trace) serves the full trace with its observations.
    detail = await api.get(f"/api/observability/runs/{row['traceId']}/trace")
    assert detail["traceId"] == row["traceId"]
    assert "spans" in detail
    # Every served span carries the neutral kind the reader mapped from the backend's
    # observation type; the probe's attempt is a TOOL span.
    kinds = [span["kind"] for span in detail["spans"]]
    assert set(kinds) <= {"LLM", "TOOL", "CHAIN", "EVENT"}, kinds
    assert "TOOL" in kinds, kinds

    # The backend's declaration is its metrics measures and dimensions alone.
    capabilities = await api.get("/api/observability/capabilities")
    assert set(capabilities) == {"metrics"}


@pytest.mark.needs("helper:llm")
async def test_a_model_calls_model_request_is_an_observation_under_its_trace(
    monitoring_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    # The one model request of a call on ``/api/model-call`` is one LLM span of the trace the
    # call's runs-index row names, below the trace's root: its own input holds the question, its
    # output the model's answer, its usage the figures the provider reported.
    api = monitoring_stack.api()
    question, answer = uniq("question"), uniq("answer")
    llm_stub.reset()
    llm_stub.script([{"content": answer, "usage": {"input_tokens": 11, "output_tokens": 7}}])

    body = await api.post("/api/model-call", json={"input": {"text": question}}, timeout=60.0)
    assert body["answer"] == answer

    async def traced_row() -> dict[str, Any] | None:
        rows = [row for row in await listed(api) if row.get("runId") == body["run_id"] and row.get("traceId")]
        return rows[0] if rows else None

    row = await wait_for_async(
        traced_row,
        deadline=30.0,
        message=f"the model call {body['run_id']} never produced a runs-index row with a non-null traceId",
    )
    assert (row["kind"], row["door"]) == ("model-call", "api:model-call")
    trace_id = row["traceId"]

    def ancestors(spans: list[dict[str, Any]], span: dict[str, Any]) -> list[dict[str, Any]]:
        by_id = {one["id"]: one for one in spans}
        chain: list[dict[str, Any]] = []
        parent = by_id.get(span["parentId"])
        while parent is not None:
            chain.append(parent)
            parent = by_id.get(parent["parentId"])
        return chain

    async def model_requests_below_the_root() -> list[dict[str, Any]] | None:
        """The trace's LLM spans, once each one's ancestors are served up to the root."""
        try:
            detail = await api.get(f"/api/observability/runs/{trace_id}/trace")
        except Exception:
            return None
        requests = [span for span in detail["spans"] if span["kind"] == "LLM"]
        chains = [ancestors(detail["spans"], request) for request in requests]
        return requests if chains and all(chain and chain[-1]["parentId"] is None for chain in chains) else None

    (request,) = await wait_for_async(
        model_requests_below_the_root,
        deadline=60.0,
        message=f"the trace {trace_id} never served a model-request span below its root",
    )
    assert request["traceId"] == trace_id, request
    assert question in json.dumps(request["input"]), request
    assert answer in json.dumps(request["output"]), request
    assert (request["inputTokens"], request["outputTokens"]) == (11, 7), request


async def _create_preset(api, name: str, base_tool: str, fixed_kwargs: dict) -> None:
    await api.post(
        "/api/presets",
        json={
            "name": name,
            "base_tool": base_tool,
            "description": "runs deep-link composed e2e",
            "fixed_kwargs": fixed_kwargs,
        },
    )


def _runs_row(rows: list[dict[str, Any]], preset: str) -> dict[str, Any] | None:
    for row in rows:
        if row.get("preset") == preset:
            return row
    return None


async def _traced_row(api: ApiClient, preset: str) -> dict[str, Any] | None:
    """The runs-index row of ``preset``'s run once it carries a trace id."""
    row = _runs_row(await listed(api), preset)
    return row if row is not None and row.get("traceId") else None


@pytest.mark.needs("probe-tools")
async def test_direct_run_tool_of_a_preset_opens_a_trace_root_and_populates_the_runs_deep_link(
    monitoring_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    # A DIRECT ``/api/run-tool`` of a registered preset has no ambient trace, so the
    # chokepoint opens a ROOT span and deposits the ambient carrier: the runs-index row is
    # born with the root's trace id, deep-linked from ``/api/runs`` to that one trace.
    api = monitoring_stack.api()
    name = uniq("dlpreset")
    await _create_preset(api, name, "e2e_echo", {"payload": uniq("p")})

    await api.post("/api/run-tool", json={"tool_name": name, "arguments": {}})

    row = await wait_for_async(
        lambda: _traced_row(api, name),
        deadline=30.0,
        message="direct preset run-tool never produced a runs-index row with a non-null traceId",
    )
    trace_id = row["traceId"]
    assert trace_id

    # DEEP LINK resolves to the trace the row names, its body carrying the run's spans
    # (Langfuse ingestion is async, hence the generous deadline).
    async def trace_resolves() -> bool:
        try:
            detail = await api.get(f"/api/observability/runs/{trace_id}/trace")
        except Exception:
            return False
        return isinstance(detail, dict) and detail.get("traceId") == trace_id and bool(detail.get("spans"))

    await wait_for_async(
        trace_resolves,
        deadline=60.0,
        message="the direct preset run's runs-index deep link never resolved to its trace",
    )


@pytest.mark.needs("probe-tools")
async def test_mcp_call_of_a_preset_registers_a_runs_index_row(
    monitoring_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    # An MCP ``tools/call`` goes through the SAME ``run_tool`` seam as the in-process door, so
    # an MCP-invoked preset registers its runs-index row here too, deep-linked to the trace
    # root the chokepoint opens.
    api = monitoring_stack.api()
    name = uniq("mcppreset")
    await _create_preset(api, name, "e2e_echo", {"payload": uniq("p")})

    async with monitoring_stack.mcp() as mcp:
        await mcp.call_tool(name, {})

    await wait_for_async(
        lambda: _traced_row(api, name),
        deadline=30.0,
        message="MCP-invoked preset registered no runs-index row with a traceId",
    )


@pytest.mark.needs("probe-tools", "kind:states")
async def test_a_run_with_a_deferred_step_is_one_trace_with_one_root(
    monitoring_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    # A preset of the defer probe, run through ``/api/run-tool``, defers a preset of
    # ``e2e_record_probe`` in a states unit. The deferred call runs after the reply, in the
    # caller's trace: its ``deferred-call:<tool>`` span is a child of the span live when it
    # was deferred, the target's own spans (its graph and the graph's two nodes) sit under
    # it, the target's runs-index row is stamped with that trace, and the trace has one root.
    api = monitoring_stack.api()
    target = uniq("dftarget")
    await _create_preset(api, target, "e2e_record_probe", {})
    caller = uniq("dfcaller")
    await _create_preset(api, caller, "e2e_defer_after_reply", {"target": target})

    answer = await api.post("/api/run-tool", json={"tool_name": caller, "arguments": {}}, expect=200)
    assert answer["kind"] == "result", answer
    trace_id = answer["result"]["trace_id"]
    live_span_id = answer["result"]["span_id"]
    deferred_name = f"deferred-call:{target}"
    target_nodes = {"first", "second"}

    async def target_row_in_the_trace() -> dict | None:
        row = _runs_row(await listed(api), target)
        return row if row is not None and row.get("traceId") == trace_id else None

    await wait_for_async(
        target_row_in_the_trace,
        deadline=30.0,
        message=f"the deferred preset {target!r} never registered a runs-index row stamped with the trace {trace_id}",
    )

    async def trace_with_the_deferred_step() -> dict | None:
        try:
            detail = await api.get(f"/api/observability/runs/{trace_id}/trace")
        except Exception:
            return None
        spans = detail.get("spans") if isinstance(detail, dict) else None
        names = {span.get("name") for span in spans or []}
        return detail if {deferred_name, *target_nodes} <= names else None

    detail = await wait_for_async(
        trace_with_the_deferred_step,
        deadline=60.0,
        message=f"the trace {trace_id} never served its {deferred_name!r} span and the target's {target_nodes} spans",
    )
    spans = detail["spans"]
    roots = [span for span in spans if span["parentId"] is None]
    assert len(roots) == 1, roots
    (deferred,) = [span for span in spans if span["name"] == deferred_name]
    assert deferred["parentId"] == live_span_id, deferred

    parent_of = {span["id"]: span["parentId"] for span in spans}

    def ancestors(span_id: str) -> list[str]:
        chain: list[str] = []
        parent = parent_of.get(span_id)
        while parent is not None:
            chain.append(parent)
            parent = parent_of.get(parent)
        return chain

    assert [span for span in spans if span["parentId"] == deferred["id"]], spans
    for node in target_nodes:
        (node_span,) = [span for span in spans if span["name"] == node]
        assert deferred["id"] in ancestors(node_span["id"]), (node_span, spans)
