"""``tai mcp`` — inspect and configure mounted MCP servers.

Thin wrappers over the ``/api/mcp-config*`` and ``/api/mcp-status*`` routes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from tai42_cli.commands._add_entries import read_add_entries
from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    parse_json_value,
    read_text_file,
    seg,
)
from tai42_cli.render import one_line, print_json, print_records, write_text

app = typer.Typer(
    name="mcp",
    help="Inspect and configure mounted MCP servers.",
    no_args_is_help=True,
)


@app.command("status")
@covers(("GET", "/api/mcp-status"))
def mcp_status(ctx: typer.Context) -> None:
    """Snapshot the live MCP binding status.

    Example: ``tai mcp status``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/mcp-status")
    emit_result(ctx_obj, data)


@app.command("schema")
@covers(("GET", "/api/mcp-config/schema"))
def mcp_config_schema(ctx: typer.Context) -> None:
    """Get the JSON schema for one MCP-config entry.

    Example: ``tai mcp schema``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/mcp-config/schema")
    emit_result(ctx_obj, data)


@app.command("set")
@covers(("POST", "/api/mcp-config"))
def set_mcp_config(
    ctx: typer.Context,
    file: Annotated[
        Path,
        typer.Option("--file", dir_okay=False, readable=True, help="A JSON file with the full 'mcp' list."),
    ],
) -> None:
    """Replace the MCP config section from a JSON file and hot-reload.

    The file is the full replacement MCP list, either a bare JSON array or an
    object carrying an ``"mcp"`` list.

    Example: ``tai mcp set --file mcp.json``
    """
    ctx_obj = app_context(ctx)
    parsed = parse_json_value(read_text_file(file, param_hint="--file"), param_hint="--file")
    if isinstance(parsed, dict) and "mcp" in parsed:
        mcp = parsed["mcp"]
    elif isinstance(parsed, list):
        mcp = parsed
    else:
        raise typer.BadParameter("file must be a JSON list or an object with an 'mcp' list", param_hint="--file")
    with ctx_obj.client() as client:
        data = client.post("/api/mcp-config", json={"mcp": mcp})
    emit_result(ctx_obj, data)


@app.command("add")
@covers(("POST", "/api/mcp-config/entries"))
def add_mcp_entries(
    ctx: typer.Context,
    file: Annotated[
        Path,
        typer.Option("--file", dir_okay=False, readable=True, help="A JSON file with the MCP entries to add."),
    ],
    replace: Annotated[
        bool,
        typer.Option("--replace", help="Replace entries whose title already exists (in place) instead of refusing."),
    ] = False,
) -> None:
    """Add MCP config entries to the manifest and hot-reload.

    The file is ONE entry object, a bare JSON array of entries, or an object
    carrying an ``"entries"`` list. Without ``--replace`` an entry whose title
    already exists is refused.

    Example: ``tai mcp add --file entries.json``
    """
    ctx_obj = app_context(ctx)
    entries = read_add_entries(file)
    with ctx_obj.client() as client:
        data = client.post("/api/mcp-config/entries", json={"entries": entries, "replace": replace})
    emit_result(ctx_obj, data)


@app.command("remove")
@covers(("DELETE", "/api/mcp-config/entries/{title}"))
def remove_mcp_entry(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="MCP server title.")],
) -> None:
    """Remove one MCP config entry by title and hot-reload.

    Persisted removal (see `deregister` for runtime-only detach).

    Example: ``tai mcp remove my-server``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/mcp-config/entries/{seg(title)}")
    emit_result(ctx_obj, data)


def _targets_body(target: list[str] | None) -> dict[str, list[str] | None]:
    return {"targets": list(target) if target else None}


@app.command("reload")
@covers(("POST", "/api/mcp-status/{title}/reload"))
def reload_mcp(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="MCP server title.")],
    target: Annotated[
        list[str] | None, typer.Option("--target", help="A worker to restrict the fan-out to (repeatable).")
    ] = None,
) -> None:
    """Reload a single MCP server by title.

    Without ``--target`` the response is the single-worker status; with one or more
    the confirmed fleet fan-out is awaited and per-worker results are returned.

    Example: ``tai mcp reload my-server``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/mcp-status/{seg(title)}/reload", json=_targets_body(target))
    emit_result(ctx_obj, data)


_ADVERTISED_COLUMNS = ["name", "selected", "bound", "unbound_reason", "description"]


@app.command("tools")
@covers(("GET", "/api/mcp-status/{title}/advertised-tools"))
def list_mcp_advertised_tools(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="MCP server title.")],
) -> None:
    """List every tool an MCP server advertised at its bind, with whether the entry picks it and whether it is bound.

    The answering worker reads the listing it bound the server from; it never starts the server.
    Each row gives the tool's served name, whether the entry's selection picks it, whether
    it is bound, why a picked tool is not bound, and its description. A name the entry's
    selection lists that the server no longer advertises follows as a "not advertised" row.

    Example: ``tai mcp tools my-server``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/mcp-status/{seg(title)}/advertised-tools")
    if ctx_obj.json_output:
        print_json(data)
        return
    rows: list[dict[str, Any]] = [
        {column: tool.get(column) for column in _ADVERTISED_COLUMNS} for tool in data.get("tools", [])
    ]
    rows.extend({"name": name, "unbound_reason": "not advertised"} for name in data.get("unadvertised", []))
    print_records(rows, _ADVERTISED_COLUMNS, json_output=False)


@app.command("pick")
@covers(("PUT", "/api/mcp-config/entries/{title}/tool-filter"))
def pick_mcp_tools(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="MCP server title.")],
    include: Annotated[
        list[str] | None, typer.Option("--include", help="Mount only this served tool name (repeatable).")
    ] = None,
    exclude: Annotated[
        list[str] | None, typer.Option("--exclude", help="Mount every tool but this served name (repeatable).")
    ] = None,
    pick_all: Annotated[bool, typer.Option("--all", help="Mount every tool the server advertises.")] = False,
) -> None:
    """Set which of an MCP server's tools are mounted: an include list, an exclude list, or all.

    Exactly one of ``--include``, ``--exclude`` or ``--all`` is given. A pick that would
    stop mounting a tool something still uses is refused, naming each holder.

    Example: ``tai mcp pick my-server --include my_server__search``
    """
    modes = [bool(include), bool(exclude), pick_all]
    if modes.count(True) != 1:
        raise typer.BadParameter("give --include, --exclude or --all")
    body = {"include": list(include or []), "exclude": list(exclude or [])}
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/mcp-config/entries/{seg(title)}/tool-filter", json=body)
    emit_result(ctx_obj, data)


@app.command("settings")
@covers(("PUT", "/api/mcp-config/entries/{title}/settings"))
def set_mcp_server_settings(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="MCP server title.")],
    call_timeout_seconds: Annotated[
        float | None,
        typer.Option("--call-timeout-seconds", help="Seconds one call to a tool of this server may take."),
    ] = None,
    probe_timeout_seconds: Annotated[
        float | None, typer.Option("--probe-timeout-seconds", help="Seconds this server's start may take.")
    ] = None,
    schema_max_depth: Annotated[
        int | None, typer.Option("--schema-max-depth", help="Deepest nesting accepted in its tools' schemas.")
    ] = None,
) -> None:
    """Set an MCP server's own call timeout, start timeout and schema depth.

    A value not given is unset, and the installation's applies.

    Example: ``tai mcp settings my-server --call-timeout-seconds 600``
    """
    given = {
        "call_timeout_seconds": call_timeout_seconds,
        "probe_timeout_seconds": probe_timeout_seconds,
        "schema_max_depth": schema_max_depth,
    }
    body = {field: value for field, value in given.items() if value is not None}
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/mcp-config/entries/{seg(title)}/settings", json=body)
    emit_result(ctx_obj, data)


_FAILED_COLUMNS = [
    "worker",
    "title",
    "display_name",
    "owner_display_name",
    "status",
    "category",
    "message",
    "http_status",
]


@app.command("failed")
@covers(("GET", "/api/mcp-status/failed"))
def list_failed_mcps(
    ctx: typer.Context,
    target: Annotated[
        list[str] | None, typer.Option("--target", help="A worker to restrict the listing to (repeatable).")
    ] = None,
) -> None:
    """List the MCP servers skipped by the viability check (down/slow at boot or reload).

    One row per server and worker. A worker that gave no list follows as one line with its
    outcome and the reason; a report that reached no worker prints its error alone.

    Example: ``tai mcp failed``
    """
    ctx_obj = app_context(ctx)
    params = {"targets": list(target)} if target else None
    with ctx_obj.client() as client:
        data = client.get("/api/mcp-status/failed", params=params)
    if ctx_obj.json_output:
        emit_result(ctx_obj, data)
        return
    if not data["reachable"]:
        write_text(data["error"])
        return
    listed = [result for result in data["results"] if result["outcome"] == "applied"]
    rows = [{"worker": result["name"], **server} for result in listed for server in result["payload"]]
    emit_records(ctx_obj, rows, _FAILED_COLUMNS)
    for result in data["results"]:
        outcome = result["outcome"]
        if outcome != "applied":
            reason = result["error"] if outcome == "failed" else result["detail"]
            write_text(one_line(f"{result['name']}: {outcome} {reason}"))


@app.command("reload-failed")
@covers(("POST", "/api/mcp-status/reload-failed"))
def reload_failed_mcps(
    ctx: typer.Context,
    target: Annotated[
        list[str] | None, typer.Option("--target", help="A worker to restrict the fan-out to (repeatable).")
    ] = None,
) -> None:
    """Re-probe every failed MCP server and attach the ones now viable.

    Example: ``tai mcp reload-failed``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/mcp-status/reload-failed", json=_targets_body(target))
    emit_result(ctx_obj, data)


@app.command("deregister")
@covers(("POST", "/api/mcp-status/{title}/deregister"))
def deregister_mcp(
    ctx: typer.Context,
    title: Annotated[str, typer.Argument(help="MCP server title.")],
    target: Annotated[
        list[str] | None, typer.Option("--target", help="A worker to restrict the fan-out to (repeatable).")
    ] = None,
) -> None:
    """Detach a single MCP server's tools by title (the removal counterpart of reload).

    Runtime-only detach; for persisted removal see `remove`.

    Example: ``tai mcp deregister my-server``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/mcp-status/{seg(title)}/deregister", json=_targets_body(target))
    emit_result(ctx_obj, data)
