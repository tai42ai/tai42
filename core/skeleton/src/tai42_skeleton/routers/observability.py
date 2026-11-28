"""HTTP routes for the observability surface — ``/api/observability/*``.

Account-wide runs observability sourced exclusively from the vendor-neutral
monitoring READ contract (``tai42_contract.monitoring``): aggregate metrics, a
filterable run list, single-run trace detail, and CSV/JSON exports. A "run" is a
monitoring **trace** (keyed by ``trace_id``); there is no other source.

All eight routes are AUTHED. A trace embeds the full input/output of every tool
and model call in a run — arguments, results, prompts, completions — so these
reads are data-bearing and must sit behind the Studio credential, never public.

The six enveloped reads (capabilities, metrics, run list, single-trace detail and outline, one span's
resolved value) are thin
adapters over operations in ``tai42_skeleton.operations.observability``: the query
string is decoded into the neutral filter/paging types here at the HTTP edge (the
context extractors raise ``BadRequestError`` → 400), then the operation runs
request-free. The two DOWNLOAD routes (a single trace as a JSON file, the run
list as a CSV/JSON file) stay handlers: they answer a raw attachment with a
``Content-Disposition`` header, not the ``{"data": ...}`` envelope.

The reader is fetched per request from the process monitoring registry
(``get_monitoring().reader``) so a reload swaps the backend without stale
capture; with no backend registered the no-op reader answers with EMPTY data
(not an error). The reader's methods are async and awaited directly.

Errors are loud. Four typed monitoring errors are mapped: a read the backend
cannot serve at all is ``MonitoringReadNotSupportedError`` → 501, a request outside
a reading backend's declaration is ``MonitoringReadNotServedError`` → 400 and a read
whose window/paging is too broad is ``MonitoringReadTooBroadError`` → 400 — each
with a ``code`` the UI keys its dedicated state on; ``TraceNotFoundError`` → 404 on the
trace routes. Every other exception propagates as a 500 — no blanket catch, no
silent degrade. The by-model panel is driven by the backend's declared capability,
not a swallowed query error (see ``get_metrics``). Success bodies are
``{"data": ...}``; failures are ``{"error": "<message>"}``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.monitoring import (
    MonitoringError,
    MonitoringReadNotServedError,
    MonitoringReadNotSupportedError,
    MonitoringReadTooBroadError,
    PayloadRefUnresolvedError,
    TraceNotFoundError,
)
from tai42_kit.doors import register_door
from tai42_kit.monitoring import resolve_refs

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.monitoring.registry import get_monitoring
from tai42_skeleton.operations import BadRequestError, operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import validation_error_fields
from tai42_skeleton.operations.observability import (
    _READ_NOT_SERVED_CODE,
    _READ_NOT_SUPPORTED_CODE,
    _READ_TOO_BROAD_CODE,
    ExportRunsQuery,
)
from tai42_skeleton.operations.observability import get_metrics as _get_metrics_op
from tai42_skeleton.operations.observability import (
    get_observability_capabilities as _get_observability_capabilities_op,
)
from tai42_skeleton.operations.observability import get_resolved_span_value as _get_resolved_span_value_op
from tai42_skeleton.operations.observability import get_run_trace as _get_run_trace_op
from tai42_skeleton.operations.observability import get_run_trace_outline as _get_run_trace_outline_op
from tai42_skeleton.operations.observability import list_observability_runs as _list_observability_runs_op
from tai42_skeleton.routers.observability_support import (
    EXPORT_FORMATS,
    RequestParseError,
    csv_safe,
    derive_run,
    map_trace,
    one_of,
    parse_paging,
    parse_run_filter,
    parse_time_range,
    select_granularity,
)

#: The observability family's door.
API_OBSERVABILITY_DOOR = DoorDeclaration(
    name="api:observability",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_OBSERVABILITY_DOOR)

logger = logging.getLogger(__name__)

# Bulk-export guardrail: cap rows so a huge range cannot stream unbounded. When
# exceeded, the response flags truncation (no silent loss).
_EXPORT_CAP = 5000

_CSV_COLUMNS = [
    "traceId",
    "createdAt",
    "status",
    "cost",
    "latencyMs",
    "totalTokens",
    "inputPreview",
    "outputPreview",
]


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _monitoring_read_error_response(exc: MonitoringError) -> JSONResponse:
    """Map a typed monitoring READ fault to its enveloped answer, carrying ``code`` for the UI.

    The single seam the handler-native download routes funnel their reader faults
    through (mirroring the enveloped reads' ``_translate_reader_errors``): a read the
    backend cannot serve at all is a 501 the UI renders its dedicated 'read not
    supported' state on; a request outside a reading backend's declaration is a 400
    the UI renders its request-fault state on; a read whose window/paging is too broad
    is a 400 the caller narrows (the ``code`` the UI renders its 'narrow the request'
    state on). Each
    carries the backend's own guidance verbatim. Any other monitoring error is not a
    read fault and propagates loudly rather than being mislabelled.
    """
    if isinstance(exc, MonitoringReadTooBroadError):
        return JSONResponse({"error": str(exc), "code": _READ_TOO_BROAD_CODE}, status_code=400)
    if isinstance(exc, MonitoringReadNotServedError):
        return JSONResponse({"error": str(exc), "code": _READ_NOT_SERVED_CODE}, status_code=400)
    if isinstance(exc, MonitoringReadNotSupportedError):
        return JSONResponse({"error": str(exc), "code": _READ_NOT_SUPPORTED_CODE}, status_code=501)
    raise exc


# ---------------------------------------------------------------------------
# HTTP-edge query extractors for the read operations
# ---------------------------------------------------------------------------


async def _extract_metrics_query(request: Request) -> dict[str, Any]:
    """Decode the metrics query string into the operation's flat params.

    Maps the module-local ``RequestParseError`` to the door's explicit 400.
    """
    try:
        t0, t1 = parse_time_range(request)
        granularity = select_granularity(t0, t1, request.query_params.get("granularity"))
    except RequestParseError as exc:
        raise BadRequestError(str(exc)) from exc
    return {"t0": t0, "t1": t1, "granularity": granularity}


async def _extract_runs_query(request: Request) -> dict[str, Any]:
    """Decode the run-list query string into the operation's flat params.

    Maps the module-local ``RequestParseError`` to the door's explicit 400.
    """
    try:
        t0, t1 = parse_time_range(request)
        run_filter, order_by = parse_run_filter(request)
        page, page_size = parse_paging(request)
    except RequestParseError as exc:
        raise BadRequestError(str(exc)) from exc
    return {"t0": t0, "t1": t1, "run_filter": run_filter, "order_by": order_by, "page": page, "page_size": page_size}


get_metrics = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_metrics_op),
    door=API_OBSERVABILITY_DOOR.name,
    path="/api/observability/metrics",
    method="GET",
    context_extractor=_extract_metrics_query,
    action="read",
)

get_observability_capabilities = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_observability_capabilities_op),
    door=API_OBSERVABILITY_DOOR.name,
    path="/api/observability/capabilities",
    method="GET",
    action="read",
)

list_runs = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_observability_runs_op),
    door=API_OBSERVABILITY_DOOR.name,
    path="/api/observability/runs",
    method="GET",
    context_extractor=_extract_runs_query,
    action="read",
)

get_run_trace = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_run_trace_op),
    door=API_OBSERVABILITY_DOOR.name,
    path="/api/observability/runs/{trace_id}/trace",
    method="GET",
    action="read",
)

get_run_trace_outline = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_run_trace_outline_op),
    door=API_OBSERVABILITY_DOOR.name,
    path="/api/observability/runs/{trace_id}/trace/outline",
    method="GET",
    action="read",
)

get_resolved_span_value = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_resolved_span_value_op),
    door=API_OBSERVABILITY_DOOR.name,
    path="/api/observability/runs/{trace_id}/spans/{span_id}/resolved",
    method="GET",
    action="read",
)


class TraceExportQuery(BaseModel):
    """The trace export's options."""

    resolve: bool = Field(
        default=False, description="Resolve every span's input/output record references before export."
    )


# ---------------------------------------------------------------------------
# Exports (handler-native downloads — a raw attachment, not the JSON envelope)
# ---------------------------------------------------------------------------


@http_surface().custom_route(
    "/api/observability/runs/{trace_id}/trace/export",
    door=API_OBSERVABILITY_DOOR.name,
    methods=["GET"],
    summary="Export a run's trace as a JSON download",
    tags=["observability"],
    response_model=None,
    no_body_reason="Trace export: raw JSON attachment download",
    success_media_types={"GET": ("application/octet-stream",)},
    query_model=TraceExportQuery,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(400, 401, 404, 501, 502),
        success_status=200,
    ),
    action="read",
)
async def export_run_trace(request: Request) -> Response:
    """Single run's full trace as a downloadable JSON file; ``resolve=true`` resolves every span's references first."""
    trace_id = request.path_params["trace_id"]
    try:
        query = TraceExportQuery.model_validate(dict(request.query_params))
    except ValidationError as exc:
        return JSONResponse({"error": validation_error_fields(exc)}, status_code=400)
    resolve = query.resolve
    reader = get_monitoring().reader
    try:
        trace = await reader.get_trace(trace_id)
        if resolve:
            observations = trace.observations or []
            resolved = await resolve_refs([[o.input, o.output] for o in observations], reader, trace_id=trace_id)
            trace = trace.model_copy(
                update={
                    "observations": [
                        o.model_copy(update={"input": value[0], "output": value[1]})
                        for o, value in zip(observations, resolved, strict=True)
                    ]
                }
            )
    except (MonitoringReadTooBroadError, MonitoringReadNotServedError, MonitoringReadNotSupportedError) as exc:
        return _monitoring_read_error_response(exc)
    except TraceNotFoundError:
        return _error("Run trace not found", 404)
    except PayloadRefUnresolvedError as exc:
        return _error(str(exc), 502)

    body = json.dumps(map_trace(trace), default=str, indent=2)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="trace-{trace_id}.json"'},
    )


@http_surface().custom_route(
    "/api/observability/runs/export",
    door=API_OBSERVABILITY_DOOR.name,
    methods=["GET"],
    summary="Export runs as a CSV download",
    tags=["observability"],
    response_model=None,
    no_body_reason="Runs export: text/csv attachment download",
    success_media_types={"GET": ("text/csv", "application/octet-stream")},
    query_model=ExportRunsQuery,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(400, 401, 501),
        success_status=200,
    ),
    action="read",
)
async def export_runs(request: Request) -> Response:
    """Bulk export of the filtered run list as CSV (default) or JSON.

    Honors the same advanced filters as the run list. Capped at ``_EXPORT_CAP`` rows;
    truncation is flagged in-band (never a silent loss).
    """
    try:
        t0, t1 = parse_time_range(request)
        run_filter, order_by = parse_run_filter(request)
    except RequestParseError as exc:
        return _error(str(exc), 400)
    fmt = request.query_params.get("format", "csv")
    if fmt not in EXPORT_FORMATS:
        return _error(f"format must be {one_of(EXPORT_FORMATS)}", 400)

    reader = get_monitoring().reader
    try:
        summaries = await reader.export_traces(
            from_timestamp=t0,
            to_timestamp=t1,
            max_rows=_EXPORT_CAP,
            filter_=run_filter,
            order_by=order_by,
        )
    except (MonitoringReadTooBroadError, MonitoringReadNotServedError, MonitoringReadNotSupportedError) as exc:
        return _monitoring_read_error_response(exc)

    truncated = len(summaries) > _EXPORT_CAP
    rows = [derive_run(t) for t in summaries[:_EXPORT_CAP]]
    if truncated:
        logger.warning("runs export truncated at %d rows", _EXPORT_CAP)

    if fmt == "json":
        payload = {"items": rows, "truncated": truncated}
        return Response(
            content=json.dumps(payload, default=str, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="runs.json"'},
        )

    return _csv_response(rows, truncated=truncated)


def _csv_response(rows: list[dict], *, truncated: bool) -> Response:
    import csv
    import io

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        # input/output previews are structured values — serialize for the CSV cell.
        flat = dict(row)
        for key in ("inputPreview", "outputPreview"):
            v = flat.get(key)
            if v is not None and not isinstance(v, str):
                flat[key] = json.dumps(v, ensure_ascii=False)
        writer.writerow({k: csv_safe(v) for k, v in flat.items()})
    if truncated:
        buf.write(f"# truncated at {_EXPORT_CAP} rows\n")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="runs.csv"'},
    )
