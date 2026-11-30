"""``tai traces`` — inspect a run's trace.

Thin wrappers over the ``/api/observability/runs/{trace_id}*`` routes, each serving a trace
to the caller whose run it is (``404 trace <id> is not yours or does not exist`` to any other).
``--export`` switches a command from the enveloped read to its download variant, printed raw.
The runs themselves are listed with ``tai runs list``.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_result,
    fetch_download,
    seg,
)

app = typer.Typer(
    name="traces",
    help="Inspect a run's trace.",
    no_args_is_help=True,
)


@app.command("get")
@covers(
    ("GET", "/api/observability/runs/{trace_id}/trace"),
    ("GET", "/api/observability/runs/{trace_id}/trace/export"),
)
def get_trace(
    ctx: typer.Context,
    trace_id: Annotated[str, typer.Argument(help="Trace id.")],
    export: Annotated[bool, typer.Option("--export", help="Download the full trace as a JSON file instead.")] = False,
) -> None:
    """Get one run's full trace, or download it as JSON with ``--export``.

    Example: ``tai traces get trace_abc``
    """
    ctx_obj = app_context(ctx)
    if export:
        typer.echo(fetch_download(ctx_obj, "GET", f"/api/observability/runs/{seg(trace_id)}/trace/export"))
        return
    with ctx_obj.client() as client:
        data = client.get(f"/api/observability/runs/{seg(trace_id)}/trace")
    emit_result(ctx_obj, data)


@app.command("value")
@covers(("GET", "/api/observability/runs/{trace_id}/spans/{span_id}/resolved"))
def span_value(
    ctx: typer.Context,
    trace_id: Annotated[str, typer.Argument(help="Trace id.")],
    span_id: Annotated[str, typer.Argument(help="Span (observation) id.")],
    field: Annotated[str, typer.Option("--field", help="The span field: input or output.")] = "input",
    pointer: Annotated[
        str | None, typer.Option("--pointer", help="RFC 6901 JSON pointer into the field (e.g. /messages/0).")
    ] = None,
) -> None:
    """Read one span field's value with every record reference resolved.

    Example: ``tai traces value trace_abc span_1 --field output --pointer /outputs/n``
    """
    ctx_obj = app_context(ctx)
    params = compact({"field": field, "pointer": pointer})
    with ctx_obj.client() as client:
        data = client.get(f"/api/observability/runs/{seg(trace_id)}/spans/{seg(span_id)}/resolved", params=params)
    emit_result(ctx_obj, data)


@app.command("outline")
@covers(("GET", "/api/observability/runs/{trace_id}/trace/outline"))
def trace_outline(
    ctx: typer.Context,
    trace_id: Annotated[str, typer.Argument(help="Trace id.")],
) -> None:
    """Get one run's span tree: every span with its parent, kind, status and metadata, without input/output.

    Example: ``tai traces outline trace_abc``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/observability/runs/{seg(trace_id)}/trace/outline")
    emit_result(ctx_obj, data)


@app.command("capabilities")
@covers(("GET", "/api/observability/capabilities"))
def capabilities(ctx: typer.Context) -> None:
    """Show what the monitoring backend serves: the page maximum, the sorts and the sort/filter combinations.

    Example: ``tai traces capabilities``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/observability/capabilities")
    emit_result(ctx_obj, data)
