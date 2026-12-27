"""A fake in-memory monitoring reader implementing the contract's async ``MonitoringReader`` protocol, installed
through the process monitoring registry, and the requests and trace reads the observability router meets."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from tai42_contract.monitoring import (
    Dimension,
    Measure,
    MetricsCapability,
    MetricsResult,
    MetricsRow,
    MonitoringObservation,
    MonitoringTrace,
    ObservationNotFoundError,
    TraceNotFoundError,
)

from tai42_skeleton.monitoring.noop import NoOpWriter
from tai42_skeleton.monitoring.registry import register_monitoring

from .._http_requests import http_request


def observability_request(query: str = "", **path_params) -> Request:
    """A ``GET`` to the observability router carrying ``query`` and ``path_params``."""
    return http_request("GET", "/api/observability", query=query, path_params=path_params)


class _FakeWriter(NoOpWriter):
    pass


class _FakeMonitoring:
    def __init__(self, reader: FakeMonitoringReader) -> None:
        self._reader = reader
        self._writer = _FakeWriter()

    @property
    def reader(self) -> FakeMonitoringReader:
        return self._reader

    @property
    def writer(self) -> _FakeWriter:
        return self._writer


_FULL_CAPABILITY = MetricsCapability(measures=frozenset(Measure), dimensions=frozenset(Dimension))


class FakeMonitoringReader:
    def __init__(self) -> None:
        self.summary_rows: list[MetricsRow] = []
        self.series_rows: list[MetricsRow] = []
        self.model_rows: list[MetricsRow] = []
        self.traces_by_id: dict[str, MonitoringTrace] = {}
        self.capability: MetricsCapability = _FULL_CAPABILITY
        self.query_error: Exception | None = None
        self.model_query_error: Exception | None = None
        self.get_trace_error: Exception | None = None
        self.trace_reads: list[bool] = []
        self.observation_reads: list[str] = []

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

    async def get_trace(self, trace_id: str, *, with_payloads: bool = True) -> MonitoringTrace:
        self.trace_reads.append(with_payloads)
        return self._held(trace_id)

    def _held(self, trace_id: str) -> MonitoringTrace:
        if self.get_trace_error is not None:
            raise self.get_trace_error
        trace = self.traces_by_id.get(trace_id)
        if trace is None:
            raise TraceNotFoundError(f"trace {trace_id!r} not found")
        return trace

    async def list_spans_in_window(self, t0, t1, *, run=None, kind=None, filter_=None, order_by=None):
        return []

    async def get_observation(self, trace_id: str, observation_id: str) -> MonitoringObservation:
        self.observation_reads.append(observation_id)
        trace = self._held(trace_id)
        for observation in trace.observations:
            if observation.id == observation_id:
                return observation
        raise ObservationNotFoundError(f"observation {observation_id!r} not found")


def install_monitoring_reader(reader: FakeMonitoringReader) -> FakeMonitoringReader:
    """Serve ``reader`` as the process monitoring backend's reader."""
    register_monitoring(lambda: _FakeMonitoring(reader))
    return reader


@pytest.fixture
def reads_trace(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """Whether the caller reads the trace through its runs-index row, per test: every trace by default."""
    verdict = {"reads": True}

    async def reads(_trace_id: str) -> bool:
        return verdict["reads"]

    monkeypatch.setattr("tai42_skeleton.operations.runs.caller_reads_trace", reads)
    return verdict
