"""``tai runs`` — list, export and prune the platform runs index.

Thin wrappers over the ``/api/runs`` routes: the paginated, filterable list of the runs
the caller reads (``--export`` downloads the same list unpaged as CSV or JSON, printed raw)
and the retention prune (a fenced, deployment-wide purge, exactly like the checkpoint
sweep).
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from tai42_cli.commands._common import (
    PageCursor,
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    print_download,
)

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
            help=(
                "Filter your own runs to one park lifecycle by interaction id (the parked run and every resume of it). "
                "A run keeps the first question it carries: one resumed from a question and stopped on another stays "
                "under the first, and the second question's id finds only the runs of its own answer."
            ),
        ),
    ] = None,
    outcome: Annotated[
        str | None,
        typer.Option("--outcome", help="Filter to one outcome: running, success, error, parked, or aborted."),
    ] = None,
    from_: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Inclusive lower bound on the run start as an ISO-8601 instant with its zone (Z or an offset).",
        ),
    ] = None,
    to: Annotated[
        str | None,
        typer.Option(
            "--to",
            help="Inclusive upper bound on the run start as an ISO-8601 instant with its zone (Z or an offset).",
        ),
    ] = None,
    cursor: PageCursor = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    export: Annotated[bool, typer.Option("--export", help="Download the filtered list instead of paging it.")] = False,
    fmt: Annotated[
        str | None, typer.Option("--format", help="Export format: csv (the default) or json; only with --export.")
    ] = None,
) -> None:
    """List the runs you may read, newest first.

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
        print_download(ctx_obj, "GET", "/api/runs/export", params=params)
        return
    if fmt is not None:
        raise typer.BadParameter("--format applies only with --export", param_hint="--format")
    if cursor is not None:
        params["cursor"] = cursor
    if page_size is not None:
        params["page_size"] = str(page_size)
    with ctx_obj.client() as client:
        data = client.get("/api/runs", params=params or None)
    if not ctx_obj.json_output:
        data = {
            **data,
            "items": [{**row, "connections": _connections_cell(row.get("connections") or [])} for row in data["items"]],
        }
    emit_records(
        ctx_obj,
        data,
        [
            "runId",
            "kind",
            "door",
            "principal",
            "key",
            "tool",
            "preset",
            "version",
            "session",
            "turn",
            "outcome",
            "startedAt",
            "endedAt",
            "costUsd",
            "inputTokens",
            "outputTokens",
            "attempts",
            "connections",
        ],
        items_key="items",
    )


def _connections_cell(entries: list[dict[str, Any]]) -> str:
    """A run's connection entries in words: how many, how many of them shared, and each fall-back setting."""
    settings = [entry["setting"] for entry in entries if "setting" in entry]
    shared = [entry["shared"] for entry in entries if "setting" not in entry]
    parts: list[str] = []
    if shared:
        parts.append(f"{len(shared)} ({sum(shared)} shared)" if any(shared) else str(len(shared)))
    parts.extend(f"setting {name}" for name in settings)
    return ", ".join(parts)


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
