"""The runs-index router: the list door's scope from the bound identity, its whole and
facts-only views, its query parsing (filters, paging, time range) and its refusals, the export
door's formats and bound, and the prune door's store-off / retention-disabled / active paths.

Handlers are driven directly as coroutines with real ``Request`` objects carrying a
query string (the observability-router test idiom). The store is a spy recording the
filter/page it is handed; ``component_store_configured`` / ``run_index_settings`` are
stubbed so the doors run fully offline.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.tools import Tool

import tai42_skeleton.operations.runs as ops
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.projection import _make_tool
from tai42_skeleton.routers import runs as router
from tai42_skeleton.runs.models import (
    RunIndexCursor,
    RunIndexFilter,
    RunIndexPage,
    RunOutcome,
    RunRow,
    RunScope,
    ScopedRunRow,
)
from tai42_skeleton.runs.settings import RunIndexSettings

from .._http_requests import http_request
from .._http_responses import response_data, response_error, response_json

_ORDER_KEY = "5f0c6f8e-6a43-4d47-9a54-0c2b8f1d2e3a"


def _q(**params) -> str:
    return urlencode(params)


class _SpyStore:
    def __init__(self, rows: list[ScopedRunRow] | None = None) -> None:
        self.rows = rows or []
        self.list_calls: list[dict] = []
        self.trace_scopes: list[RunScope] = []
        self.pruned_cutoff: datetime | None = None

    async def list(
        self, scope: RunScope, filter_: RunIndexFilter, *, limit: int, after: RunIndexCursor | None = None
    ) -> RunIndexPage:
        self.list_calls.append({"scope": scope, "filter": filter_, "limit": limit, "after": after})
        page = self.rows[:limit]
        if len(self.rows) <= limit:
            return RunIndexPage(rows=page, next=None)
        last = page[-1].row
        return RunIndexPage(
            rows=page, next=RunIndexCursor(started_at=datetime.fromisoformat(last.started_at), order_key=last.order_key)
        )

    async def reads_trace(self, scope: RunScope, trace_id: str) -> bool:
        self.trace_scopes.append(scope)
        return True

    async def prune(self, cutoff: datetime) -> int:
        self.pruned_cutoff = cutoff
        return 4


def _row(
    run_id: str,
    outcome: RunOutcome = "success",
    interaction_id: str | None = None,
    resumed_interactions: list[str] | None = None,
    *,
    error: str | None = None,
    whole: bool = True,
) -> ScopedRunRow:
    row = RunRow(
        run_id=run_id,
        kind="tool",
        door="mcp",
        principal="person-1",
        key="key-1",
        tool_name="wx",
        preset_name="wx",
        preset_version=2,
        trace_id="trace-x",
        session_id=None,
        turn=None,
        interaction_id=interaction_id,
        outcome=outcome,
        error=error,
        started_at="2026-01-01T12:00:00+00:00",
        ended_at="2026-01-01T12:00:02+00:00",
        cost_usd=0.25,
        input_tokens=10,
        output_tokens=3,
        attempts=[{"attempt": 1, "outcome": "success"}],
        calls=[],
        connections=[{"connection_id": "c-1", "shared": False}],
        resumed_interactions=resumed_interactions or [],
        order_key=_ORDER_KEY,
    )
    return ScopedRunRow(row=row, whole=whole)


@pytest.fixture
def store(monkeypatch) -> _SpyStore:
    spy = _SpyStore()
    monkeypatch.setattr(ops, "component_store_configured", lambda _c: True)
    monkeypatch.setattr(ops, "get_run_index_store", lambda: spy)
    monkeypatch.setattr(ops, "run_index_settings", lambda: SimpleNamespace(retention_days=None, max_page_size=200))
    monkeypatch.setattr(ops, "runs_export_settings", lambda: SimpleNamespace(max_rows=3))
    return spy


@pytest.fixture
def caller(monkeypatch) -> dict[str, object]:
    """The bound identity the list reads its scope from: an unrestricted ``person-1`` reading preset ``wx``."""
    facts: dict[str, object] = {"every": False, "restricted": None, "principal": "person-1"}

    async def readable() -> set[str]:
        return {"wx"}

    monkeypatch.setattr(ops, "acts_as_every_owner", lambda: facts["every"])
    monkeypatch.setattr(ops, "restricted_identity", lambda: facts["restricted"])
    monkeypatch.setattr(ops, "acting_principal", lambda: facts["principal"])
    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.readable_preset_names", readable)
    return facts


# -- list door ---------------------------------------------------------------


async def test_list_returns_the_whole_row_to_its_principal(store, caller):
    store.rows = [
        _row("r1", outcome="parked", interaction_id="i-1", resumed_interactions=["i-r1", "i-r2"]),
        _row("r2"),
    ]
    resp = await router.list_runs(http_request("GET", "/api/runs"))
    assert resp.status_code == 200
    items = response_data(resp)["items"]
    assert [i["runId"] for i in items] == ["r1", "r2"]
    first = items[0]
    assert (first["kind"], first["door"], first["principal"], first["key"]) == ("tool", "mcp", "person-1", "key-1")
    assert first["tool"] == "wx"
    assert (first["preset"], first["version"], first["traceId"], first["outcome"]) == ("wx", 2, "trace-x", "parked")
    assert (first["costUsd"], first["inputTokens"], first["outputTokens"]) == (0.25, 10, 3)
    assert first["connections"] == [{"connection_id": "c-1", "shared": False}]
    assert first["attempts"] == [{"attempt": 1, "outcome": "success"}]
    assert first["interactionId"] == "i-1"
    assert first["resumedInteractions"] == ["i-r1", "i-r2"]
    assert items[1]["interactionId"] is None


async def test_a_failed_run_s_whole_row_carries_its_error_and_any_other_null(store, caller):
    store.rows = [_row("r1", outcome="error", error="it broke"), _row("r2")]
    items = response_data(await router.list_runs(http_request("GET", "/api/runs")))["items"]
    assert [(item["outcome"], item["error"]) for item in items] == [("error", "it broke"), ("success", None)]


async def test_a_row_read_through_its_preset_comes_as_its_facts_only(store, caller):
    store.rows = [_row("r1", outcome="error", error="it broke", whole=False)]
    (item,) = response_data(await router.list_runs(http_request("GET", "/api/runs")))["items"]
    assert item == {
        "kind": "tool",
        "door": "mcp",
        "preset": "wx",
        "outcome": "error",
        "costUsd": 0.25,
        "inputTokens": 10,
        "outputTokens": 3,
        "startedAt": "2026-01-01T12:00:00+00:00",
        "endedAt": "2026-01-01T12:00:02+00:00",
    }


async def test_the_scope_is_the_callers_own_rows_and_the_presets_it_reads(store, caller):
    await router.list_runs(http_request("GET", "/api/runs"))
    assert store.list_calls[0]["scope"] == RunScope(principal="person-1", presets=("wx",))


async def test_a_restricted_keys_scope_is_its_own_rows_alone(store, caller):
    caller["restricted"] = "key-1"
    await router.list_runs(http_request("GET", "/api/runs"))
    assert store.list_calls[0]["scope"] == RunScope(key="key-1")


async def test_with_access_control_off_the_scope_is_every_row(store, caller):
    caller["every"] = True
    await router.list_runs(http_request("GET", "/api/runs"))
    assert store.list_calls[0]["scope"] == RunScope(every_row=True)


async def test_list_passes_every_filter_through(store, caller):
    await router.list_runs(
        http_request(
            "GET",
            "/api/runs",
            query=_q(
                preset="wx", version="3", principal="person-1", session="s-9", interaction="i-9", outcome="aborted"
            ),
        )
    )
    f = store.list_calls[0]["filter"]
    assert (f.preset, f.version, f.principal, f.session, f.interaction, f.outcome) == (
        "wx",
        3,
        "person-1",
        "s-9",
        "i-9",
        "aborted",
    )


async def test_list_parses_time_range(store, caller):
    await router.list_runs(
        http_request(
            "GET", "/api/runs", query=_q(**{"from": "2026-01-01T00:00:00+00:00", "to": "2026-01-02T00:00:00+00:00"})
        )
    )
    f = store.list_calls[0]["filter"]
    assert f.t0 == datetime(2026, 1, 1, tzinfo=UTC)
    assert f.t1 == datetime(2026, 1, 2, tzinfo=UTC)


async def test_export_reads_a_time_bound_in_its_own_zone(store, caller):
    query = _q(**{"from": "2026-01-01T02:00:00+02:00", "to": "2026-01-02T00:00:00Z", "format": "json"})
    await router.export_runs(http_request("GET", "/api/runs", query=query))
    f = store.list_calls[0]["filter"]
    assert (f.t0, f.t1) == (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))


async def test_the_tool_door_refuses_a_time_bound_with_no_zone(store, caller):
    tool = Tool.from_function(_make_tool(operation_metadata_of(ops.list_runs)), name="list_runs")
    filters = dict.fromkeys(("preset", "version", "principal", "session", "interaction", "outcome", "t1", "cursor"))
    with pytest.raises(FastMCPValidationError, match="t0\n  Input should have timezone info"):
        await tool.run({**filters, "t0": "2026-01-01T00:00:00", "page_size": 2})
    assert store.list_calls == []


async def test_a_page_with_rows_past_it_answers_the_cursor_its_next_page_reads_after(store, caller):
    store.rows = [_row(f"r{i}") for i in range(3)]
    first = response_data(await router.list_runs(http_request("GET", "/api/runs", query=_q(page_size="2"))))
    assert [item["runId"] for item in first["items"]] == ["r0", "r1"]
    assert first["next_cursor"] is not None
    await router.list_runs(http_request("GET", "/api/runs", query=_q(page_size="2", cursor=first["next_cursor"])))
    assert store.list_calls[0]["after"] is None
    assert store.list_calls[1]["after"] == RunIndexCursor(
        started_at=datetime(2026, 1, 1, 12, tzinfo=UTC), order_key=_ORDER_KEY
    )


async def test_the_tool_door_pages_with_the_next_cursor_its_first_page_answered(store, caller):
    store.rows = [_row(f"r{i}") for i in range(3)]
    tool = Tool.from_function(_make_tool(operation_metadata_of(ops.list_runs)), name="list_runs")
    filters = dict.fromkeys(("preset", "version", "principal", "session", "interaction", "outcome", "t0", "t1"))
    first = (await tool.run({**filters, "cursor": None, "page_size": 2})).structured_content
    assert first is not None
    await tool.run({**filters, "cursor": first["next_cursor"], "page_size": 2})
    assert store.list_calls[1]["after"] == RunIndexCursor(
        started_at=datetime(2026, 1, 1, 12, tzinfo=UTC), order_key=_ORDER_KEY
    )


async def test_the_last_page_answers_no_cursor(store, caller):
    store.rows = [_row("r0"), _row("r1")]
    data = response_data(await router.list_runs(http_request("GET", "/api/runs", query=_q(page_size="2"))))
    assert data["next_cursor"] is None


@pytest.mark.parametrize("cursor", ["not-a-cursor", "MjAyNg", "bm90LWEtZGF0ZQBub3QtYS11dWlk"])
async def test_a_malformed_cursor_is_400(store, caller, cursor):
    resp = await router.list_runs(http_request("GET", "/api/runs", query=_q(cursor=cursor)))
    assert resp.status_code == 400
    assert response_error(resp) == "'cursor' is malformed; use only a next_cursor a prior page returned"
    assert store.list_calls == []


async def test_list_page_size_is_clamped_to_cap(store, caller, monkeypatch):
    monkeypatch.setattr(ops, "run_index_settings", lambda: SimpleNamespace(retention_days=None, max_page_size=50))
    await router.list_runs(http_request("GET", "/api/runs", query=_q(page_size="9999")))
    assert store.list_calls[0]["limit"] == 50


_REFUSED_FILTERS = [
    ({"version": "notanint"}, "version", "int_parsing"),
    ({"outcome": "bogus"}, "outcome", "literal_error"),
    ({"from": "not-a-date"}, "from", "datetime_from_date_parsing"),
    ({"to": "not-a-date"}, "to", "datetime_from_date_parsing"),
    ({"from": "2026-01-01T00:00:00"}, "from", "timezone_aware"),
    ({"to": "2026-01-01"}, "to", "timezone_aware"),
]


@pytest.mark.parametrize(
    ("query", "member", "refusal"), [*_REFUSED_FILTERS, ({"page_size": "0"}, "page_size", "greater_than_equal")]
)
async def test_a_list_query_its_model_refuses_is_a_422_naming_the_member(store, caller, query, member, refusal):
    resp = await router.list_runs(http_request("GET", "/api/runs", query=_q(**query)))
    assert resp.status_code == 422
    assert response_json(resp) == {"error": "invalid query parameters", "fields": [{"loc": [member], "type": refusal}]}
    assert store.list_calls == []


@pytest.mark.parametrize("store_on", [True, False])
async def test_the_tool_door_refuses_an_unknown_outcome_by_its_input_schema(store, caller, monkeypatch, store_on):
    monkeypatch.setattr(ops, "component_store_configured", lambda _c: store_on)
    tool = Tool.from_function(_make_tool(operation_metadata_of(ops.list_runs)), name="list_runs")
    assert tool.parameters["properties"]["outcome"]["anyOf"][0]["enum"] == [
        "running",
        "success",
        "error",
        "parked",
        "aborted",
    ]
    filters = dict.fromkeys(("preset", "version", "principal", "session", "interaction", "t0", "t1"))
    with pytest.raises(
        FastMCPValidationError, match="outcome\n  Input should be 'running', 'success', 'error', 'parked' or 'aborted'"
    ):
        await tool.run({**filters, "outcome": "bogus", "cursor": None, "page_size": 2})
    assert store.list_calls == []


async def test_list_store_off_is_empty_page(monkeypatch):
    monkeypatch.setattr(ops, "component_store_configured", lambda _c: False)
    resp = await router.list_runs(http_request("GET", "/api/runs"))
    data = response_data(resp)
    assert data == {"items": [], "next_cursor": None}


@pytest.mark.parametrize("page_size", ["0", "-5"])
async def test_with_the_store_off_a_page_size_below_one_is_still_refused(monkeypatch, page_size):
    monkeypatch.setattr(ops, "component_store_configured", lambda _c: False)
    resp = await router.list_runs(http_request("GET", "/api/runs", query=_q(page_size=page_size)))
    assert resp.status_code == 422
    assert response_json(resp)["fields"] == [{"loc": ["page_size"], "type": "greater_than_equal"}]


# -- trace check -------------------------------------------------------------


async def test_the_trace_check_reads_the_callers_whole_scope_and_no_preset_record(store, caller, monkeypatch):
    async def no_preset_read() -> set[str]:
        raise AssertionError("the trace check reads no preset record")

    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.readable_preset_names", no_preset_read)
    assert await ops.caller_reads_trace("trace-x") is True
    assert store.trace_scopes == [RunScope(principal="person-1")]


# -- export door -------------------------------------------------------------


async def test_export_json_is_the_list_unpaged_under_the_same_scope_and_views(store, caller):
    store.rows = [_row("r1"), _row("r2", whole=False)]
    resp = await router.export_runs(
        http_request("GET", "/api/runs", query=_q(format="json", outcome="success", cursor="ignored"))
    )
    assert resp.status_code == 200
    body = response_json(resp)
    assert [item.get("runId") for item in body["items"]] == ["r1", None]
    call = store.list_calls[0]
    assert (call["limit"], call["after"], call["filter"].outcome) == (3, None, "success")
    assert call["scope"] == RunScope(principal="person-1", presets=("wx",))


async def test_export_csv_downloads_every_row_and_guards_formula_cells(store, caller, monkeypatch):
    row = _row("r1")
    store.rows = [ScopedRunRow(row=replace(row.row, door="=cmd"), whole=True)]
    resp = await router.export_runs(http_request("GET", "/api/runs"))
    assert resp.status_code == 200
    assert resp.media_type == "text/csv"
    header, line = bytes(resp.body).decode().strip().splitlines()
    assert header.startswith("runId,kind,door,principal,key,tool,preset,version,outcome")
    assert line.startswith("r1,tool,'=cmd,person-1,key-1,wx,wx,2,success")


async def test_export_csv_carries_every_field_of_a_whole_row_and_the_facts_of_a_facts_only_one(store, caller):
    store.rows = [
        _row("r1", "error", resumed_interactions=["i-1"], error="it broke"),
        _row("r2", "error", error="it broke", whole=False),
    ]
    json_items = json.loads(
        bytes((await router.export_runs(http_request("GET", "/api/runs", query=_q(format="json")))).body)
    )["items"]
    resp = await router.export_runs(http_request("GET", "/api/runs"))
    reader = csv.DictReader(io.StringIO(bytes(resp.body).decode()))
    whole, facts = list(reader)
    assert set(reader.fieldnames or ()) == set(json_items[0])
    assert (whole["error"], json_items[0]["error"]) == ("it broke", "it broke")
    assert json.loads(whole["connections"]) == [{"connection_id": "c-1", "shared": False}]
    assert json.loads(whole["attempts"]) == [{"attempt": 1, "outcome": "success"}]
    assert (json.loads(whole["calls"]), json.loads(whole["resumedInteractions"])) == ([], ["i-1"])
    assert {column for column, cell in facts.items() if cell} == {
        column for column, value in json_items[1].items() if value is not None
    }


def test_the_export_publishes_the_filters_and_its_format_and_no_paging() -> None:
    from tai42_skeleton.cli.openapi import build_openapi_spec

    published = [p["name"] for p in build_openapi_spec()["paths"]["/api/runs/export"]["get"]["parameters"]]
    assert published == ["preset", "version", "principal", "session", "interaction", "outcome", "from", "to", "format"]


async def test_an_export_past_its_bound_is_413_never_a_cut_file(store, caller):
    store.rows = [_row(f"r{i}") for i in range(4)]
    resp = await router.export_runs(http_request("GET", "/api/runs", query=_q(format="json")))
    assert resp.status_code == 413
    assert response_error(resp) == "the export exceeds TAI_RUNS_EXPORT_MAX_ROWS (3); narrow the filters"


@pytest.mark.parametrize(
    ("query", "member", "refusal"), [*_REFUSED_FILTERS, ({"format": "xml"}, "format", "literal_error")]
)
async def test_an_export_query_its_model_refuses_is_a_422_naming_the_member(store, caller, query, member, refusal):
    resp = await router.export_runs(http_request("GET", "/api/runs", query=_q(**query)))
    assert resp.status_code == 422
    assert response_json(resp) == {"error": "invalid query parameters", "fields": [{"loc": [member], "type": refusal}]}
    assert store.list_calls == []


# -- prune door --------------------------------------------------------------


async def test_prune_store_off_skips(monkeypatch):
    monkeypatch.setattr(ops, "component_store_configured", lambda _c: False)
    resp = await router.prune_runs(http_request("POST", "/api/runs"))
    data = response_data(resp)
    assert data["pruned_count"] == 0
    assert "not configured" in data["skipped"]


async def test_prune_retention_disabled_skips(store):
    # store fixture leaves retention_days=None (unset) — runs are kept forever.
    resp = await router.prune_runs(http_request("POST", "/api/runs"))
    data = response_data(resp)
    assert data["pruned_count"] == 0
    assert "retention disabled" in data["skipped"]
    assert store.pruned_cutoff is None


async def test_prune_active_deletes_and_reports(store, monkeypatch):
    monkeypatch.setattr(ops, "run_index_settings", lambda: SimpleNamespace(retention_days=30, max_page_size=200))
    resp = await router.prune_runs(http_request("POST", "/api/runs"))
    data = response_data(resp)
    assert data["retention_days"] == 30
    assert data["pruned_count"] == 4
    assert store.pruned_cutoff is not None
    assert store.pruned_cutoff < datetime.now(UTC)


async def test_the_retention_setting_deletes_only_when_the_clean_up_runs(store, caller, monkeypatch):
    monkeypatch.setattr(ops, "run_index_settings", lambda: RunIndexSettings(retention_days=1))
    await router.list_runs(http_request("GET", "/api/runs"))
    assert store.pruned_cutoff is None
    await router.prune_runs(http_request("POST", "/api/runs"))
    cutoff = store.pruned_cutoff
    assert cutoff is not None
    assert datetime.now(UTC) - cutoff >= timedelta(days=1)
