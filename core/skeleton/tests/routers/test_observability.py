"""Observability router: metrics composition and query parsing, single-trace
detail + 404, the typed monitoring-error mappings (501 read-not-supported /
400 read-not-served / 404 not-found), loud propagation of any other reader
error, per-request reader fetch, the trace's JSON export, and the trace routes'
check through the caller's runs-index row.

Handlers are driven directly as coroutines with real ``Request`` objects
carrying a query string. The monitoring backend is a fake in-memory reader
implementing the contract's async ``MonitoringReader`` protocol, installed
through the process monitoring registry (``register_monitoring`` /
``reset_monitoring``)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from urllib.parse import urlencode

import pytest
from starlette.requests import Request
from tai42_contract.monitoring import (
    Dimension,
    Measure,
    MetricsCapability,
    MetricsResult,
    MetricsRow,
    MonitoringObservation,
    MonitoringReadNotServedError,
    MonitoringReadNotSupportedError,
    MonitoringTrace,
    ObservationNotFoundError,
    TraceNotFoundError,
)

from tai42_skeleton.monitoring.noop import NoOpWriter
from tai42_skeleton.monitoring.registry import register_monitoring, reset_monitoring
from tai42_skeleton.routers import observability as router

_T0 = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
_T1 = datetime(2026, 7, 1, 12, 0, 2, tzinfo=UTC)


# -- request + response helpers ----------------------------------------------


def _req(query: str = "", **path_params) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/observability",
        "headers": [],
        "query_string": query.encode(),
        "path_params": path_params,
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _q(**params) -> str:
    return urlencode(params)


def _json(resp) -> dict:
    return json.loads(bytes(resp.body))


# -- fake monitoring backend (async contract reader) -------------------------


class _FakeWriter(NoOpWriter):
    pass


class _FakeMonitoring:
    def __init__(self, reader: _FakeReader) -> None:
        self._reader = reader
        self._writer = _FakeWriter()

    @property
    def reader(self) -> _FakeReader:
        return self._reader

    @property
    def writer(self) -> _FakeWriter:
        return self._writer


_FULL_CAPABILITY = MetricsCapability(measures=frozenset(Measure), dimensions=frozenset(Dimension))


class _FakeReader:
    def __init__(self) -> None:
        self.summary_rows: list[MetricsRow] = []
        self.series_rows: list[MetricsRow] = []
        self.model_rows: list[MetricsRow] = []
        self.traces_by_id: dict[str, MonitoringTrace] = {}
        self.capability: MetricsCapability = _FULL_CAPABILITY
        self.query_error: Exception | None = None
        self.model_query_error: Exception | None = None
        self.get_trace_error: Exception | None = None

    def metrics_capability(self) -> MetricsCapability:
        return self.capability

    async def query_metrics(self, query) -> MetricsResult:
        if self.query_error is not None:
            raise self.query_error
        if Dimension.MODEL in query.dimensions:
            if self.model_query_error is not None:
                raise self.model_query_error
            return MetricsResult(rows=self.model_rows)
        if query.granularity:
            return MetricsResult(rows=self.series_rows)
        return MetricsResult(rows=self.summary_rows)

    async def get_trace(self, trace_id: str) -> MonitoringTrace:
        if self.get_trace_error is not None:
            raise self.get_trace_error
        trace = self.traces_by_id.get(trace_id)
        if trace is None:
            raise TraceNotFoundError(f"trace {trace_id!r} not found")
        return trace

    async def list_spans_in_window(self, t0, t1, *, run=None, kind=None, filter_=None, order_by=None):
        return []

    async def get_observation(self, trace_id: str, observation_id: str) -> MonitoringObservation:
        trace = await self.get_trace(trace_id)
        for observation in trace.observations:
            if observation.id == observation_id:
                return observation
        raise ObservationNotFoundError(f"observation {observation_id!r} not found")


@pytest.fixture(autouse=True)
def _reset_backend():
    reset_monitoring()
    yield
    reset_monitoring()


@pytest.fixture(autouse=True)
def reads_trace(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """Whether the caller reads the trace through its runs-index row, per test: every trace by default."""
    verdict = {"reads": True}

    async def reads(_trace_id: str) -> bool:
        return verdict["reads"]

    monkeypatch.setattr("tai42_skeleton.operations.runs.caller_reads_trace", reads)
    return verdict


def _install(reader: _FakeReader) -> _FakeReader:
    register_monitoring(lambda: _FakeMonitoring(reader))
    return reader


def _obs(**kw) -> MonitoringObservation:
    return MonitoringObservation(**kw)


def _trace(**kw) -> MonitoringTrace:
    return MonitoringTrace(**kw)


# -- GET /api/observability/metrics ------------------------------------------


def _measures(count=0, cost=0.0, tokens=0, latency=0.0) -> dict[Measure, float | None]:
    return {Measure.COUNT: count, Measure.COST: cost, Measure.TOKENS: tokens, Measure.LATENCY: latency}


async def test_metrics_composed_shape():
    reader = _install(_FakeReader())
    reader.summary_rows = [MetricsRow(measures=_measures(count=10, cost=2.5, tokens=1000, latency=1500))]
    reader.series_rows = [
        MetricsRow(bucket="2026-07-01", measures=_measures(count=4, cost=1.0, tokens=400, latency=1200)),
        MetricsRow(bucket="2026-07-02", measures=_measures(count=6, cost=1.5, tokens=600, latency=1800)),
    ]
    reader.model_rows = [
        MetricsRow(
            dimensions={Dimension.MODEL: "gpt-4o"},
            measures=_measures(count=7, cost=2.0, tokens=700, latency=1600),
        ),
        MetricsRow(
            dimensions={Dimension.MODEL: "claude"},
            measures=_measures(count=3, cost=0.5, tokens=300, latency=900),
        ),
    ]

    resp = await router.get_metrics(_req("from=7d&granularity=day"))
    assert resp.status_code == 200
    data = _json(resp)["data"]

    assert data["granularity"] == "day"
    assert data["summary"] == {
        "totalRuns": 10,
        "totalCost": 2.5,
        "totalTokens": 1000,
        "averageLatencyMs": 1500,
        "avgCostPerRun": 0.25,
        "avgTokensPerRun": 100,
        "timeToFirstTokenMs": None,
    }
    assert data["timeSeries"] == [
        {"bucket": "2026-07-01", "runs": 4, "cost": 1.0, "avgLatencyMs": 1200, "totalTokens": 400},
        {"bucket": "2026-07-02", "runs": 6, "cost": 1.5, "avgLatencyMs": 1800, "totalTokens": 600},
    ]
    # Sorted by cost desc, top 8.
    assert data["byModel"] == [
        {"model": "gpt-4o", "calls": 7, "cost": 2.0, "totalTokens": 700, "avgLatencyMs": 1600},
        {"model": "claude", "calls": 3, "cost": 0.5, "totalTokens": 300, "avgLatencyMs": 900},
    ]


async def test_metrics_empty_rows_zero_summary():
    _install(_FakeReader())  # all row sets empty
    resp = await router.get_metrics(_req(""))
    data = _json(resp)["data"]
    assert data["summary"]["totalRuns"] == 0
    assert data["summary"]["avgCostPerRun"] == 0.0
    assert data["timeSeries"] == []
    assert data["byModel"] == []


async def test_by_model_query_error_propagates_not_swallowed():
    # A backend that DECLARES the model dimension runs the by-model query hard: a
    # failure propagates loudly (mapped to 501), never swallowed into an empty panel.
    reader = _install(_FakeReader())
    reader.summary_rows = [MetricsRow(measures=_measures(count=1))]
    reader.model_query_error = MonitoringReadNotSupportedError("no observations metrics")
    resp = await router.get_metrics(_req(""))
    assert resp.status_code == 501
    assert _json(resp)["code"] == "monitoring-read-not-supported"


async def test_by_model_available_true_with_rows():
    reader = _install(_FakeReader())
    reader.model_rows = [
        MetricsRow(
            dimensions={Dimension.MODEL: "gpt-4o"},
            measures=_measures(count=7, cost=2.0, tokens=700, latency=1600),
        )
    ]
    resp = await router.get_metrics(_req(""))
    data = _json(resp)["data"]
    assert data["byModelAvailable"] is True
    assert data["byModel"] == [
        {"model": "gpt-4o", "calls": 7, "cost": 2.0, "totalTokens": 700, "avgLatencyMs": 1600},
    ]


async def test_by_model_available_true_when_empty():
    # A backend declaring the model dimension is AVAILABLE even with no rows — empty
    # is not unavailable.
    _install(_FakeReader())  # all row sets empty, full capability
    resp = await router.get_metrics(_req(""))
    data = _json(resp)["data"]
    assert data["byModelAvailable"] is True
    assert data["byModel"] == []


async def test_by_model_unavailable_when_dimension_not_declared():
    reader = _install(_FakeReader())
    reader.summary_rows = [MetricsRow(measures=_measures(count=1))]
    # The backend does not declare the model dimension: the panel is reported absent
    # (declared, not a swallowed error) and no by-model query is issued.
    reader.capability = MetricsCapability(measures=frozenset(Measure), dimensions=frozenset())
    reader.model_query_error = AssertionError("by-model query must not be issued when undeclared")
    resp = await router.get_metrics(_req(""))
    assert resp.status_code == 200
    data = _json(resp)["data"]
    assert data["byModelAvailable"] is False
    assert data["byModel"] == []
    assert data["summary"]["totalRuns"] == 1  # tiles intact
    assert "timeSeries" in data


async def test_metrics_core_measure_not_served_400():
    # A backend that reads but does not declare the core measures cannot drive the
    # tiles: the door refuses with the read-not-served code, never a zeroed dashboard.
    reader = _install(_FakeReader())
    reader.capability = MetricsCapability(measures=frozenset({Measure.COUNT}), dimensions=frozenset())
    resp = await router.get_metrics(_req(""))
    assert resp.status_code == 400
    body = _json(resp)
    assert body["code"] == "monitoring-read-not-served"
    assert "metrics measures" in body["error"]


async def test_metrics_bad_token_400():
    _install(_FakeReader())
    resp = await router.get_metrics(_req("from=nonsense"))
    assert resp.status_code == 400
    assert "Invalid from" in _json(resp)["error"]


async def test_metrics_inverted_range_400():
    _install(_FakeReader())
    resp = await router.get_metrics(_req("from=1d&to=10d"))
    assert resp.status_code == 400
    assert "before" in _json(resp)["error"]


async def test_metrics_bad_granularity_400():
    # An explicit granularity outside {hour, day, week} is malformed — it must be a
    # loud 400, not silently fall through to auto-selection.
    _install(_FakeReader())
    resp = await router.get_metrics(_req("granularity=bogus"))
    assert resp.status_code == 400
    assert "granularity" in _json(resp)["error"]


# -- GET /api/observability/runs ---------------------------------------------


async def test_get_trace_maps_full_detail():
    reader = _install(_FakeReader())
    obs = _obs(
        id="o1",
        trace_id="t1",
        parent_id=None,
        kind="LLM",
        name="call",
        level="DEFAULT",
        status_message=None,
        model="gpt-4o",
        input_tokens=1,
        output_tokens=2,
        total_tokens=3,
        start=_T0,
        end=_T1,
        metadata={"node_id": "n1"},
        input={"p": 1},
        output="ok",
    )
    reader.traces_by_id["t1"] = _trace(
        id="t1",
        timestamp=_T0,
        tags=["a"],
        total_cost=0.5,
        input={"q": "hi"},
        output="done",
        metadata={"m": 1},
        observations=[obs],
    )

    resp = await router.get_run_trace(_req("", trace_id="t1"))
    assert resp.status_code == 200
    data = _json(resp)["data"]
    assert data == {
        "traceId": "t1",
        "timestamp": _T0.isoformat(),
        "tags": ["a"],
        "totalCost": 0.5,
        "input": {"q": "hi"},
        "output": "done",
        "metadata": {"m": 1},
        "spans": [
            {
                "id": "o1",
                "parentId": None,
                "traceId": "t1",
                "name": "call",
                "kind": "LLM",
                "level": "DEFAULT",
                "statusMessage": None,
                "start": _T0.isoformat(),
                "end": _T1.isoformat(),
                "model": "gpt-4o",
                "inputTokens": 1,
                "outputTokens": 2,
                "totalTokens": 3,
                "metadata": {"node_id": "n1"},
                "input": {"p": 1},
                "output": "ok",
            }
        ],
    }


async def test_get_trace_unknown_404():
    _install(_FakeReader())  # empty store → get_trace raises TraceNotFoundError
    resp = await router.get_run_trace(_req("", trace_id="missing"))
    assert resp.status_code == 404
    assert _json(resp)["error"] == "Run trace not found"


# -- typed error mappings + loud propagation ---------------------------------


async def test_metrics_read_not_supported_501():
    reader = _install(_FakeReader())
    reader.query_error = MonitoringReadNotSupportedError("read disabled")
    resp = await router.get_metrics(_req(""))
    assert resp.status_code == 501
    body = _json(resp)
    assert body["code"] == "monitoring-read-not-supported"
    assert body["error"] == "read disabled"


async def test_trace_read_not_supported_501():
    reader = _install(_FakeReader())
    reader.get_trace_error = MonitoringReadNotSupportedError("read disabled")
    resp = await router.get_run_trace(_req("", trace_id="t1"))
    assert resp.status_code == 501
    assert _json(resp)["code"] == "monitoring-read-not-supported"


_NOT_SERVED_DOORS = [
    ("query_error", router.get_metrics, {}),
    ("get_trace_error", router.get_run_trace, {"trace_id": "t1"}),
    ("get_trace_error", router.export_run_trace, {"trace_id": "t1"}),
]


@pytest.mark.parametrize(("fault", "door", "path_params"), _NOT_SERVED_DOORS)
async def test_a_read_not_served_is_400_with_its_code_and_message(fault, door, path_params):
    reader = _install(_FakeReader())
    setattr(reader, fault, MonitoringReadNotServedError("sort 'name' is not served"))
    resp = await door(_req("", **path_params))
    assert resp.status_code == 400
    body = _json(resp)
    assert body["code"] == "monitoring-read-not-served"
    assert body["error"] == "sort 'name' is not served"


async def test_noop_reader_yields_empty_not_501():
    # No backend installed → the process no-op reader answers with empty data.
    resp = await router.get_metrics(_req(""))
    assert resp.status_code == 200
    assert _json(resp)["data"]["summary"]["totalRuns"] == 0


async def test_plain_reader_error_propagates_loudly():
    reader = _install(_FakeReader())
    reader.query_error = RuntimeError("backend exploded")
    with pytest.raises(RuntimeError):
        await router.get_metrics(_req(""))


async def test_swapping_reader_changes_response():
    r1 = _install(_FakeReader())
    r1.summary_rows = [MetricsRow(measures=_measures(count=5))]
    resp1 = await router.get_metrics(_req(""))
    assert _json(resp1)["data"]["summary"]["totalRuns"] == 5

    r2 = _install(_FakeReader())  # swap the registered backend
    r2.summary_rows = [MetricsRow(measures=_measures(count=9))]
    resp2 = await router.get_metrics(_req(""))
    assert _json(resp2)["data"]["summary"]["totalRuns"] == 9


# -- exports -----------------------------------------------------------------


async def test_export_trace_json_download():
    reader = _install(_FakeReader())
    reader.traces_by_id["t1"] = _trace(id="t1", timestamp=_T0, total_cost=0.1, observations=[])

    resp = await router.export_run_trace(_req("", trace_id="t1"))
    assert resp.status_code == 200
    assert resp.media_type == "application/json"
    assert resp.headers["Content-Disposition"] == 'attachment; filename="trace-t1.json"'
    body = json.loads(bytes(resp.body))
    assert body["traceId"] == "t1"


async def test_export_trace_unknown_404():
    _install(_FakeReader())
    resp = await router.export_run_trace(_req("", trace_id="missing"))
    assert resp.status_code == 404


async def test_export_trace_read_not_supported_501():
    # The native trace-download handler maps a read-not-supported backend to the same
    # 501 + ``code`` the enveloped reads answer (via ``_monitoring_read_error_response``).
    reader = _install(_FakeReader())
    reader.get_trace_error = MonitoringReadNotSupportedError("read disabled")
    resp = await router.export_run_trace(_req("", trace_id="t1"))
    assert resp.status_code == 501
    assert _json(resp)["code"] == "monitoring-read-not-supported"


# -- the trace read through its runs-index row --------------------------------


@pytest.mark.parametrize(
    ("door", "path_params", "query"),
    [
        (router.get_run_trace, {"trace_id": "t1"}, ""),
        (router.get_run_trace_outline, {"trace_id": "t1"}, ""),
        (router.get_resolved_span_value, {"trace_id": "t1", "span_id": "s1"}, "field=input"),
        (router.export_run_trace, {"trace_id": "t1"}, ""),
    ],
)
async def test_a_trace_the_caller_does_not_read_through_its_row_is_404_on_every_trace_route(
    reads_trace, door, path_params, query
):
    reader = _install(_FakeReader())
    reader.traces_by_id["t1"] = _trace(id="t1", timestamp=_T0, observations=[_obs(id="s1", trace_id="t1")])
    reads_trace["reads"] = False
    resp = await door(_req(query, **path_params))
    assert resp.status_code == 404
    assert _json(resp)["error"] == "trace t1 is not yours or does not exist"
