"""``tai media-formats`` — the conversions of one file format into another, and the places that convert.

Thin wrappers over the ``/api/media-formats*`` routes. A conversion stands in the caller's own list or, set by
an administrator, in the list for everyone; ``--for-everyone`` picks the second.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

import typer

from tai42_cli.commands._common import app_context, covers, emit_result, seg
from tai42_cli.commands._conversion_options import ConvertOption, conversion_lines
from tai42_cli.render import print_json, print_records

app = typer.Typer(
    name="media-formats",
    help="Manage the conversions of one file format into another and the places that convert.",
    no_args_is_help=True,
)

places_app = typer.Typer(name="places", invoke_without_command=True)
app.add_typer(places_app)

_FORMAT_COLUMNS = ["FORMAT", "LABEL", "KIND"]
_CONVERSION_COLUMNS = ["OWNER", "FROM", "TO", "TOOL", "FILE ARGUMENT", "DEFAULT", "LOADED"]
_PLACE_COLUMNS = ["KIND", "NAME", "OWNER", "CONVERTS"]

_FromFormat = Annotated[
    str, typer.Argument(metavar="FROM", help="The format a file has, as a MIME type, e.g. application/pdf.")
]
_ToFormat = Annotated[
    str, typer.Argument(metavar="TO", help="The format it is turned into, as a MIME type, e.g. text/plain.")
]
_Tool = Annotated[str, typer.Argument(metavar="TOOL", help="The tool's name.")]
_ForEveryone = Annotated[
    bool,
    typer.Option("--for-everyone", help="Change the list for everyone instead of your own (administrators only)."),
]


def _list_path(for_everyone: bool) -> str:
    """The address of the list a change goes to."""
    return "/api/media-formats/conversions" if for_everyone else "/api/media-formats/my-conversions"


def _format_row(media_format: Mapping[str, Any]) -> dict[str, Any]:
    return {"FORMAT": media_format["format"], "LABEL": media_format["label"], "KIND": media_format["kind"]}


def _conversion_row(conversion: Mapping[str, Any]) -> dict[str, Any]:
    owner = conversion["owner"]
    return {
        "OWNER": "everyone" if owner is None else owner,
        "FROM": conversion["from_format"],
        "TO": conversion["to_format"],
        "TOOL": conversion["tool"],
        "FILE ARGUMENT": conversion["file_argument"],
        "DEFAULT": conversion["is_default"],
        "LOADED": conversion["loaded"],
    }


def _place_row(place: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "KIND": place["kind"],
        "NAME": place["name"],
        "OWNER": place["owner_display_name"],
        "CONVERTS": ", ".join(f"{line['from_format']}:{line['to_format']}" for line in place["conversions"]),
    }


@app.command("list")
@covers(("GET", "/api/media-formats"))
def list_formats(ctx: typer.Context) -> None:
    """List the formats a conversion may name."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/media-formats")
    if ctx_obj.json_output:
        print_json(data)
        return
    print_records([_format_row(row) for row in data["items"]], _FORMAT_COLUMNS, json_output=False)


@app.command("conversions")
@covers(("GET", "/api/media-formats/conversions"))
def list_conversions(ctx: typer.Context) -> None:
    """List the conversions for everyone and your own."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/media-formats/conversions")
    if ctx_obj.json_output:
        print_json(data)
        return
    print_records([_conversion_row(row) for row in data["items"]], _CONVERSION_COLUMNS, json_output=False)


@app.command("declare")
@covers(("POST", "/api/media-formats/conversions"), ("POST", "/api/media-formats/my-conversions"))
def declare_conversion(
    ctx: typer.Context,
    tool: _Tool,
    from_format: _FromFormat,
    to_format: _ToFormat,
    file_argument: Annotated[
        str | None,
        typer.Option(
            "--file-argument",
            metavar="NAME",
            help="The argument the file's link is given to, where the tool takes several.",
        ),
    ] = None,
    make_default: Annotated[
        bool, typer.Option("--make-default", help="Make it the default where the pair has one already.")
    ] = False,
    for_everyone: _ForEveryone = False,
) -> None:
    """Declare that a tool turns one format into another."""
    ctx_obj = app_context(ctx)
    body = {
        "from_format": from_format,
        "to_format": to_format,
        "tool": tool,
        "file_argument": file_argument,
        "make_default": make_default,
    }
    with ctx_obj.client() as client:
        data = client.post(_list_path(for_everyone), json=body)
    if ctx_obj.json_output:
        print_json(data)
        return
    print_records([_conversion_row(data)], _CONVERSION_COLUMNS, json_output=False)


@app.command("set-default")
@covers(
    ("PUT", "/api/media-formats/conversions/{from_format}/{to_format}/default"),
    ("PUT", "/api/media-formats/my-conversions/{from_format}/{to_format}/default"),
)
def set_default_conversion(
    ctx: typer.Context,
    from_format: _FromFormat,
    to_format: _ToFormat,
    tool: _Tool,
    for_everyone: _ForEveryone = False,
) -> None:
    """Make a tool the default of a pair."""
    ctx_obj = app_context(ctx)
    path = f"{_list_path(for_everyone)}/{seg(from_format)}/{seg(to_format)}/default"
    with ctx_obj.client() as client:
        data = client.put(path, json={"tool": tool})
    if ctx_obj.json_output:
        print_json(data)
        return
    print_records([_conversion_row(data)], _CONVERSION_COLUMNS, json_output=False)


@app.command("remove")
@covers(
    ("DELETE", "/api/media-formats/conversions/{from_format}/{to_format}/{tool}"),
    ("DELETE", "/api/media-formats/my-conversions/{from_format}/{to_format}/{tool}"),
)
def remove_conversion(
    ctx: typer.Context,
    from_format: _FromFormat,
    to_format: _ToFormat,
    tool: _Tool,
    for_everyone: _ForEveryone = False,
) -> None:
    """Remove a conversion."""
    ctx_obj = app_context(ctx)
    path = f"{_list_path(for_everyone)}/{seg(from_format)}/{seg(to_format)}/{seg(tool)}"
    with ctx_obj.client() as client:
        data = client.delete(path)
    emit_result(ctx_obj, data)


@places_app.callback()
@covers(("GET", "/api/media-formats/places"))
def list_places(ctx: typer.Context) -> None:
    """List the routes, agent templates and presets that can convert files."""
    if ctx.invoked_subcommand is not None:
        return
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/media-formats/places")
    if ctx_obj.json_output:
        print_json(data)
        return
    print_records([_place_row(row) for row in data["items"]], _PLACE_COLUMNS, json_output=False)


@places_app.command("set")
@covers(("PUT", "/api/media-formats/places/{kind}/{name}"))
def set_place(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(metavar="KIND", help="The place's kind, as the list of places shows it.")],
    name: Annotated[str, typer.Argument(metavar="NAME", help="The place's name.")],
    convert: ConvertOption = None,
) -> None:
    """Set which files a route, an agent template or a preset converts."""
    ctx_obj = app_context(ctx)
    body = {"conversions": conversion_lines(convert)}
    with ctx_obj.client() as client:
        data = client.put(f"/api/media-formats/places/{seg(kind)}/{seg(name)}", json=body)
    if ctx_obj.json_output:
        print_json(data)
        return
    print_records([_place_row(data)], _PLACE_COLUMNS, json_output=False)
