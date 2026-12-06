"""``tai runs`` — list, export and prune the platform runs index.

Thin wrappers over the ``/api/runs`` routes: the paginated, filterable list of the runs
the caller reads (``--export`` downloads the same list unpaged as CSV or JSON, printed raw)
and the retention prune (a fenced, deployment-wide purge, exactly like the checkpoint
sweep).
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import app_context, compact, covers, emit_records, emit_result, fetch_download

app = typer.Typer(
    name="runs",
    help="List and prune the platform runs index.",
    no_args_is_help=True,
)


@app.command("list")
@covers(("GET", "/api/runs"), ("GET", "/api/runs/export"))
def list_runs(
    ctx: typer.Context,
    preset: Annotated[str | None, typer.Option("--preset", help="Filter to one preset name.")] = None,
    version: Annotated[
        int | None, typer.Option("--version", help="Filter your own runs to one preset version.")
    ] = None,
    principal: Annotated[
        str | None,
        typer.Option("--principal", help="Filter your own runs to one principal (the account a run acted as)."),
    ] = None,
    session: Annotated[str | None, typer.Option("--session", help="Filter your own turn runs to one session.")] = None,
    interaction: Annotated[
        str | None,
        typer.Option(
            "--interaction",
            help="Filter your own runs to one park lifecycle by interaction id (the parked run and its resume).",
        ),
    ] = None,
    outcome: Annotated[
        str | None,
        typer.Option("--outcome", help="Filter to one outcome: running, success, error, parked, or aborted."),
    ] = None,
    from_: Annotated[
        str | None, typer.Option("--from", help="Inclusive lower bound on the run start as an ISO-8601 instant.")
    ] = None,
    to: Annotated[
        str | None, typer.Option("--to", help="Inclusive upper bound on the run start as an ISO-8601 instant.")
    ] = None,
    cursor: Annotated[str | None, typer.Option("--cursor", help="The next_cursor of a prior page.")] = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    export: Annotated[bool, typer.Option("--export", help="Download the filtered list instead of paging it.")] = False,
    fmt: Annotated[
        str | None, typer.Option("--format", help="Export format: csv (the default) or json; only with --export.")
    ] = None,
) -> None:
    """List the runs you read, newest first, filtered by the given flags; ``--export`` downloads them.

    Your own runs come whole — their principal, key and connections among them; a run of a preset
    you read that is another principal's comes as its facts only (kind, door, preset, outcome,
    cost, times).

    Example: ``tai runs list --preset assistant --outcome error``
    """
    ctx_obj = app_context(ctx)
    params: dict[str, str] = compact(
        {
            "preset": preset,
            "version": str(version) if version is not None else None,
            "principal": principal,
            "session": session,
            "interaction": interaction,
            "outcome": outcome,
            "from": from_,
            "to": to,
        }
    )
    if export:
        if cursor is not None or page_size is not None:
            raise typer.BadParameter("the export is unpaged; drop --cursor and --page-size", param_hint="--export")
        if fmt is not None:
            params["format"] = fmt
        typer.echo(fetch_download(ctx_obj, "GET", "/api/runs/export", params=params))
        return
    if fmt is not None:
        raise typer.BadParameter("--format applies only with --export", param_hint="--format")
    if cursor is not None:
        params["cursor"] = cursor
    if page_size is not None:
        params["pageSize"] = str(page_size)
    with ctx_obj.client() as client:
        data = client.get("/api/runs", params=params or None)
    emit_records(ctx_obj, data, route=("GET", "/api/runs"))


@app.command("prune")
@covers(("POST", "/api/runs/prune"))
def prune(ctx: typer.Context) -> None:
    """Delete runs-index rows older than the configured retention window.

    A row of a session that exists lives with the session and is kept, whatever its age.

    A deployment-wide destructive purge (admin only), mirroring the checkpoint sweep.

    Example: ``tai runs prune``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/runs/prune")
    emit_result(ctx_obj, data)
