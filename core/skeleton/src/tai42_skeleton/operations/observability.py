"""Observability read operations — ``/api/observability/*``.

Runs observability sourced from the vendor-neutral monitoring READ contract
(``tai42_contract.monitoring``): aggregate metrics and single-run trace detail. A
run's trace (keyed by ``trace_id``) is the run's nested entries with their inputs
and results, its principal's alone: every trace read is served only to a caller
who reads, whole, the runs-index row naming the trace, and answers ``404 trace
<id> is not yours or does not exist`` to every other caller.

The reader is fetched per operation from the process monitoring registry
(``get_monitoring().reader``) so a reload swaps the backend without stale
capture; with no backend registered the no-op reader answers with EMPTY data
(not an error). Three typed monitoring errors are mapped: through the shared
``_translate_reader_errors`` seam every read door funnels its reader call
through, a read the backend cannot serve at all becomes ``NotSupportedError``
(501) and a request outside a reading backend's declaration becomes
``BadRequestError`` (400) — each carrying the ``code`` the UI keys its dedicated
state on; an absent trace becomes ``NotFoundError`` (404). Every other reader
error propagates loudly as a 500. The query string is decoded into the neutral
filter/paging types at the HTTP edge (the router's context extractors, which
raise ``BadRequestError`` → 400); these operations receive the already-parsed
flat params and stay request-free.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from tai42_contract.monitoring import (
    Dimension,
    Measure,
    MetricsQuery,
    MonitoringReadNotServedError,
    MonitoringReadNotSupportedError,
    ObservationNotFoundError,
    PayloadRefUnresolvedError,
    TraceNotFoundError,
)
from tai42_kit.monitoring import payload_ref, resolve_refs

from tai42_skeleton.monitoring.registry import get_monitoring
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError, UpstreamError
from tai42_skeleton.operations.response_models.observability import (
    MetricsResult,
    ObservabilityCapabilities,
    ResolvedSpanValue,
    RunTraceOutlineView,
    RunTraceView,
)
from tai42_skeleton.routers.observability_query import MetricsGranularity
from tai42_skeleton.routers.observability_views import (
    capabilities_view,
    map_model_rows,
    map_trace,
    map_trace_outline,
    summary_from_rows,
    time_series_from_rows,
)

# The neutral measures the dashboard always requests: run count, cost, tokens and
# latency. A backend that does not serve all of them cannot drive the core tiles.
_MEASURES = [Measure.COUNT, Measure.COST, Measure.TOKENS, Measure.LATENCY]

# The ``code`` a monitoring read-not-supported answer carries so the UI can
# render its dedicated 'read not supported' state (not a generic error).
_READ_NOT_SUPPORTED_CODE = "monitoring-read-not-supported"

# The ``code`` a monitoring read-not-served answer carries so the UI can render
# the request-fault state; the filters stay.
_READ_NOT_SERVED_CODE = "monitoring-read-not-served"


@contextmanager
def _translate_reader_errors() -> Iterator[None]:
    """Map the two typed monitoring READ faults to this layer's typed errors.

    The single seam every observability read door funnels its reader call through,
    so the translation holds identically on each door with no per-door copy. A read
    the backend cannot serve at all becomes a 501 ``NotSupportedError``; a request
    outside a reading backend's declaration becomes a 400 ``BadRequestError``. Each carries the ``code`` the UI keys
    its dedicated state on, and the backend's own guidance as the message. Every
    other reader error propagates untouched (loud).
    """
    try:
        yield
    except MonitoringReadNotServedError as exc:
        raise BadRequestError(str(exc), extra={"code": _READ_NOT_SERVED_CODE}) from exc
    except MonitoringReadNotSupportedError as exc:
        raise NotSupportedError(str(exc), extra={"code": _READ_NOT_SUPPORTED_CODE}) from exc


async def assert_caller_reads_trace(trace_id: str) -> None:
    """Refuse a trace the caller does not read through its runs-index row, as the trace not being there.

    Raises :class:`NotFoundError` ``trace <id> is not yours or does not exist``.
    """
    from tai42_skeleton.operations.runs import caller_reads_trace

    if not await caller_reads_trace(trace_id):
        raise NotFoundError(f"trace {trace_id} is not yours or does not exist")


class MetricsQuerySpec(BaseModel):
    """The metrics door's optional time window and granularity.

    Spec metadata only — the door parses its query at the HTTP edge. Distinct from
    the contract's ``MetricsQuery`` (the neutral aggregation request the reader runs).
    """

    from_: str | None = Field(
        default=None,
        alias="from",
        description="Range start as an ISO instant or a relative token (e.g. ``30d``); defaults to 30 days ago.",
    )
    to: str | None = Field(
        default=None, description="Range end as an ISO instant or a relative token; defaults to now."
    )
    granularity: MetricsGranularity | None = Field(
        default=None, description="Bucket size; auto-selected from the span when omitted."
    )


@operation(
    summary="Query observability metrics",
    tags=["observability"],
    errors=[BadRequestError, NotSupportedError],
    request_model=MetricsQuerySpec,
    response_model=MetricsResult,
)
async def get_metrics(t0: datetime, t1: datetime, granularity: str) -> dict:
    """Aggregate metrics over the time range via the contract's ``query_metrics``.

    The backend DECLARES what it serves (``metrics_capability``) before any query.
    A backend that does not serve the core measures is refused (400 not served). The by-model
    panel's availability is the backend's DECLARATION that it groups by the model
    dimension — not a swallowed query error: when declared, the by-model query runs
    HARD and any failure propagates; when not declared, the panel is reported absent
    and no query is issued.
    """
    reader = get_monitoring().reader
    capability = reader.metrics_capability()

    missing = [m for m in _MEASURES if m not in capability.measures]
    if missing:
        with _translate_reader_errors():
            raise MonitoringReadNotServedError(
                f"monitoring backend does not serve the metrics measures {[m.value for m in missing]}"
            )
    by_model_available = Dimension.MODEL in capability.dimensions

    summary_query = MetricsQuery(measures=_MEASURES, from_timestamp=t0, to_timestamp=t1)
    series_query = MetricsQuery(measures=_MEASURES, from_timestamp=t0, to_timestamp=t1, granularity=granularity)
    pending = [reader.query_metrics(summary_query), reader.query_metrics(series_query)]
    if by_model_available:
        model_query = MetricsQuery(measures=_MEASURES, from_timestamp=t0, to_timestamp=t1, dimensions=[Dimension.MODEL])
        pending.append(reader.query_metrics(model_query))

    with _translate_reader_errors():
        results = await asyncio.gather(*pending)

    model_res = results[2] if by_model_available else None
    return {
        "summary": summary_from_rows(results[0].rows),
        "timeSeries": time_series_from_rows(results[1].rows),
        "byModel": map_model_rows(model_res),
        "byModelAvailable": by_model_available,
        "granularity": granularity,
    }


@operation(
    summary="Get the monitoring backend's observability capabilities",
    tags=["observability"],
    errors=[],
    response_model=ObservabilityCapabilities,
)
async def get_observability_capabilities() -> dict:
    """The metrics measures and dimensions the backend serves.

    Read from the backend's pure ``metrics_capability`` declaration; no backend query is issued.
    """
    return capabilities_view(get_monitoring().reader.metrics_capability())


@operation(
    summary="Get a run's trace",
    tags=["observability"],
    errors=[NotFoundError, NotSupportedError],
    response_model=RunTraceView,
)
async def get_run_trace(trace_id: str) -> dict:
    """Full detailed trace for one run via the contract's ``get_trace``, to a caller who reads its runs-index row.

    The contract's ``get_trace`` always returns a trace or raises: an absent trace
    is ``TraceNotFoundError`` → 404, and every other backend error propagates as a
    loud 500.
    """
    await assert_caller_reads_trace(trace_id)
    reader = get_monitoring().reader
    try:
        with _translate_reader_errors():
            trace = await reader.get_trace(trace_id)
    except TraceNotFoundError as exc:
        raise NotFoundError("Run trace not found") from exc
    return map_trace(trace)


@operation(
    summary="Get a run's trace outline",
    tags=["observability"],
    errors=[NotFoundError, NotSupportedError],
    response_model=RunTraceOutlineView,
)
async def get_run_trace_outline(trace_id: str) -> dict:
    """The span tree of one run via the contract's ``get_trace``: every span without its input and output.

    An absent trace is a 404 and a read the backend cannot serve a 501, exactly as ``get_run_trace``.
    """
    await assert_caller_reads_trace(trace_id)
    reader = get_monitoring().reader
    try:
        with _translate_reader_errors():
            trace = await reader.get_trace(trace_id, with_payloads=False)
    except TraceNotFoundError as exc:
        raise NotFoundError("Run trace not found") from exc
    return map_trace_outline(trace)


class ResolvedSpanValueQuery(BaseModel):
    """Which field of the span to resolve, and where inside it."""

    field: Literal["input", "output"] = Field(description="The span field to resolve.")
    pointer: str = Field(
        default="",
        description="RFC 6901 JSON pointer into the field's value; empty for the whole value.",
    )

    @field_validator("pointer")
    @classmethod
    def _pointer_is_rfc6901(cls, value: str) -> str:
        if value and not value.startswith("/"):
            raise ValueError("pointer must be empty or start with '/' (RFC 6901)")
        return value


@operation(
    summary="Get a run span's resolved value",
    tags=["observability"],
    errors=[NotFoundError, NotSupportedError, UpstreamError],
    request_model=ResolvedSpanValueQuery,
    response_model=ResolvedSpanValue,
)
async def get_resolved_span_value(
    trace_id: str, span_id: str, field: Literal["input", "output"], pointer: str = ""
) -> dict:
    """One span field's value at ``pointer``, with every record reference on the way and inside it resolved.

    The pointer is applied exactly as a reference's pointer: a step that lands on a
    reference resolves it and continues inside its value. An absent trace or span is a 404;
    a reference the backend does not hold (not yet ingested, or lost), or a pointer the
    record does not hold, is a 502 carrying the reason.
    """
    await assert_caller_reads_trace(trace_id)
    reader = get_monitoring().reader
    try:
        with _translate_reader_errors():
            await reader.get_observation(trace_id, span_id)
            value = await resolve_refs(
                payload_ref(span_id, field, pointer, trace_id=trace_id), reader, trace_id=trace_id
            )
    except (TraceNotFoundError, ObservationNotFoundError) as exc:
        raise NotFoundError("Run span not found") from exc
    except PayloadRefUnresolvedError as exc:
        raise UpstreamError(str(exc)) from exc
    return {"traceId": trace_id, "spanId": span_id, "field": field, "pointer": pointer, "value": value}
