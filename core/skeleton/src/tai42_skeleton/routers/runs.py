"""HTTP surface for the platform runs index — ``/api/runs``.

Thin adapters over the operations in :mod:`tai42_skeleton.operations.runs`:

* ``GET /api/runs`` — a paginated, filterable list of the runs the caller reads
  (``action="read"``). The operation adapter parses the query by ``RunsListQuery`` (a query
  it refuses is a ``422`` naming its members), then the operation runs request-free.
* ``GET /api/runs/export?format=csv|json`` — the same list unpaged under the same scope,
  filters and reduction, as a downloadable file (``action="read"``); its query is parsed by
  ``RunsExportQuery`` with the adapter's rule, and more rows than
  ``TAI_RUNS_EXPORT_MAX_ROWS`` is a ``413``, never a cut file.
* ``POST /api/runs/prune`` — the retention prune (``action="fenced"`` — a
  deployment-wide destructive purge, admin only, exactly like the checkpoint sweep).
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Literal

from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.app.http import http_surface
from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.operations.adapter import ParseRefusalError, parse_query, register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import PayloadTooLargeError
from tai42_skeleton.operations.response_models.runs import RunView
from tai42_skeleton.operations.runs import RunsFilterQuery, export_run_views
from tai42_skeleton.operations.runs import list_runs as _list_runs_op
from tai42_skeleton.operations.runs import prune_runs as _prune_runs_op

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


list_runs = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_runs_op),
    door=API_RUNS_DOOR.name,
    path="/api/runs",
    method="GET",
    action="read",
)

#: The download formats the runs export serves; ``csv`` is the default.
RunsExportFormat = Literal["csv", "json"]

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
        error_statuses=(401, 413, 422),
        success_status=200,
    ),
    action="read",
)
async def export_runs(request: Request) -> Response:
    """Every run of the list under the caller's scope and filters, unpaged, as CSV (default) or JSON."""
    try:
        query = parse_query(RunsExportQuery, request.query_params)
    except ParseRefusalError as exc:
        return JSONResponse(exc.body, status_code=exc.status)
    fmt = query.pop("format")
    try:
        views = await export_run_views(**query)
    except PayloadTooLargeError as exc:
        return _error(exc.message, 413)
    if fmt == "json":
        return Response(
            content=json.dumps({"items": views}, default=str, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="runs.json"'},
        )
    buf = io.StringIO()
    # The columns are every field of a row read whole; a facts-only row leaves the others empty.
    writer = csv.DictWriter(buf, fieldnames=list(RunView.model_fields), extrasaction="ignore")
    writer.writeheader()
    for view in views:
        writer.writerow({column: _csv_cell(view.get(column)) for column in RunView.model_fields})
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
