"""HTTP surface for the platform runs index — ``/api/runs``.

Thin adapters over the operations in :mod:`tai42_skeleton.operations.runs`:

* ``GET /api/runs`` — a paginated, filterable list of the runs the caller reads
  (``action="read"``). The query string is decoded into the operation's flat params HERE
  at the HTTP edge (a bad filter/page raises ``BadRequestError`` → 400), then the operation
  runs request-free.
* ``GET /api/runs/export?format=csv|json`` — the same list unpaged under the same scope,
  filters and reduction, as a downloadable file (``action="read"``); more rows than
  ``TAI_RUNS_EXPORT_MAX_ROWS`` is a ``413``, never a cut file.
* ``POST /api/runs/prune`` — the retention prune (``action="fenced"`` — a
  deployment-wide destructive purge, admin only, exactly like the checkpoint sweep).
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from typing import Any, Literal, get_args

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry import DeclaredRouteMetadata
from tai42_skeleton.operations import (
    BadRequestError,
    PayloadTooLargeError,
    operation_metadata_of,
    register_operation_route,
)
from tai42_skeleton.operations.runs import RunsFilterQuery, export_run_views
from tai42_skeleton.operations.runs import list_runs as _list_runs_op
from tai42_skeleton.operations.runs import prune_runs as _prune_runs_op
from tai42_skeleton.runs.models import RUN_OUTCOMES

#: The runs family's door.
API_RUNS_DOOR = DoorDeclaration(
    name="api:runs",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_RUNS_DOOR)


def _int(request: Request, key: str, default: int) -> int:
    raw = request.query_params.get(key)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise BadRequestError(f"{key!r} must be an integer") from exc


def _instant(request: Request, key: str) -> datetime | None:
    raw = request.query_params.get(key)
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError as exc:
        raise BadRequestError(f"{key!r} must be an ISO-8601 instant") from exc


def _extract_runs_filter(request: Request) -> dict[str, Any]:
    """Decode the runs filters of the query string; a malformed filter or time bound is the door's explicit 400."""
    version_raw = request.query_params.get("version")
    version: int | None = None
    if version_raw is not None:
        try:
            version = int(version_raw)
        except ValueError as exc:
            raise BadRequestError("'version' must be an integer") from exc

    outcome = request.query_params.get("outcome")
    if outcome is not None and outcome not in RUN_OUTCOMES:
        raise BadRequestError(f"'outcome' must be one of {sorted(RUN_OUTCOMES)}")

    return {
        "preset": request.query_params.get("preset"),
        "version": version,
        "principal": request.query_params.get("principal"),
        "session": request.query_params.get("session"),
        "interaction": request.query_params.get("interaction"),
        "outcome": outcome,
        "t0": _instant(request, "from"),
        "t1": _instant(request, "to"),
    }


async def _extract_runs_query(request: Request) -> dict[str, Any]:
    """Decode the runs-list query string into the operation's flat params.

    Raises the door's explicit 400 on a malformed filter, page, or time bound.
    """
    page = _int(request, "page", 1)
    page_size = _int(request, "pageSize", 50)
    if page < 1:
        raise BadRequestError("'page' must be >= 1")
    if page_size < 1:
        raise BadRequestError("'pageSize' must be >= 1")
    return {**_extract_runs_filter(request), "page": page, "page_size": page_size}


list_runs = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_runs_op),
    door=API_RUNS_DOOR.name,
    path="/api/runs",
    method="GET",
    context_extractor=_extract_runs_query,
    action="read",
)

#: The download formats the runs export serves; ``csv`` is the default.
RunsExportFormat = Literal["csv", "json"]
_EXPORT_FORMATS: tuple[RunsExportFormat, ...] = get_args(RunsExportFormat)

# The CSV columns: every field of a row read whole; a facts-only row leaves the others empty.
_CSV_COLUMNS = (
    "runId",
    "kind",
    "door",
    "tool",
    "preset",
    "version",
    "principal",
    "key",
    "outcome",
    "startedAt",
    "endedAt",
    "costUsd",
    "inputTokens",
    "outputTokens",
    "traceId",
    "session",
    "turn",
    "interactionId",
    "attempts",
    "calls",
    "connections",
    "resumedInteractions",
)

# Leading characters a spreadsheet treats as a formula; a cell starting with one is prefixed
# with ``'`` so Excel/Sheets render it as text (CSV-injection guard).
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value: Any) -> Any:
    """``value`` as a CSV cell: a list or mapping as its JSON text, a formula-leading string prefixed with ``'``."""
    if isinstance(value, list | dict):
        value = json.dumps(value, default=str)
    if isinstance(value, str) and value[:1] in _CSV_FORMULA_PREFIXES:
        return "'" + value
    return value


class RunsExportQuery(RunsFilterQuery):
    """The runs export's format atop the list's filters."""

    format: RunsExportFormat = Field(default="csv", description="Download format; defaults to ``csv``.")


def _error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


@http_surface().custom_route(
    "/api/runs/export",
    door=API_RUNS_DOOR.name,
    methods=["GET"],
    summary="Export the runs the caller reads as a CSV or JSON download",
    tags=["runs"],
    response_model=None,
    no_body_reason="Runs export: text/csv or JSON attachment download",
    success_media_types={"GET": ("text/csv", "application/octet-stream")},
    query_model=RunsExportQuery,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(400, 401, 413),
        success_status=200,
    ),
    action="read",
)
async def export_runs(request: Request) -> Response:
    """Every run of the list under the caller's scope and filters, unpaged, as CSV (default) or JSON."""
    fmt = request.query_params.get("format", "csv")
    if fmt not in _EXPORT_FORMATS:
        return _error(f"'format' must be one of {list(_EXPORT_FORMATS)}", 400)
    try:
        views = await export_run_views(**_extract_runs_filter(request))
    except BadRequestError as exc:
        return _error(exc.message, 400)
    except PayloadTooLargeError as exc:
        return _error(exc.message, 413)
    if fmt == "json":
        return Response(
            content=json.dumps({"items": views}, default=str, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="runs.json"'},
        )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for view in views:
        writer.writerow({column: _csv_cell(view.get(column)) for column in _CSV_COLUMNS})
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="runs.csv"'},
    )


prune_runs = register_operation_route(
    tai42_app,
    operation_metadata_of(_prune_runs_op),
    door=API_RUNS_DOOR.name,
    path="/api/runs/prune",
    method="POST",
    action="fenced",
)
