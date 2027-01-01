"""``tai publications`` — sites, apps and pages published at addresses of their own.

Thin wrappers over the ``/api/publications*`` routes and ``/api/publishing``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any

import typer

from tai42_cli.client import ApiClient
from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    local_failure,
    parse_json_object,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands
from tai42_cli.commands._upload_files import UploadFile, folder_files, named_files
from tai42_cli.render import print_json, print_records, write_text

app = typer.Typer(
    name="publications",
    help="Publish files, apps and pages, and manage what is published.",
    no_args_is_help=True,
)

_PublicationName = Annotated[str, typer.Argument(help="Publication name.")]
_Version = Annotated[int, typer.Argument(help="Version number.")]

_LANES = ("live", "test")


@app.command("list")
@covers(("GET", "/api/publications"))
def list_publications(
    ctx: typer.Context,
    kind: Annotated[str | None, typer.Option("--kind", help="List the publications of this kind alone.")] = None,
) -> None:
    """List the publications you may read.

    Example: ``tai publications list --kind app``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/publications")
    if kind is not None:
        data = {**data, "items": [row for row in data["items"] if row["kind"] == kind]}
    emit_records(ctx_obj, data, route=("GET", "/api/publications"))


@app.command("create")
@covers(("POST", "/api/publications"))
def create_publication(
    ctx: typer.Context,
    name: _PublicationName,
    kind: Annotated[str, typer.Option("--kind", help="files, app, or a page kind's name.")],
    target: Annotated[str | None, typer.Option("--target", help="What a publication of a page kind shows.")] = None,
    body: Annotated[
        str | None,
        typer.Option(
            "--body", help="The settings as a JSON object: any of tools, runs_as, domain, sandbox_profile and target."
        ),
    ] = None,
) -> None:
    """Create a publication; one of files or an app has nothing published yet.

    Example: ``tai publications create docs --kind files``
    """
    given = compact({"name": name, "kind": kind, "target": target})
    settings = {} if body is None else parse_json_object(body, param_hint="--body")
    twice = sorted(given.keys() & settings.keys())
    if twice:
        raise typer.BadParameter(f"{', '.join(twice)} given on the command line too", param_hint="--body")
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/publications", json={**given, **settings})
    emit_result(ctx_obj, data)


@app.command("get")
@covers(("GET", "/api/publications/{name}"))
def get_publication(ctx: typer.Context, name: _PublicationName) -> None:
    """Show a publication: its live version, its settings and its address.

    Example: ``tai publications get docs``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/publications/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("delete")
@covers(("DELETE", "/api/publications/{name}"))
def delete_publication(ctx: typer.Context, name: _PublicationName) -> None:
    """Delete a publication with its versions and files, and an app's sandboxes.

    Example: ``tai publications delete docs``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/publications/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("versions")
@covers(("GET", "/api/publications/{name}/versions"))
def list_versions(ctx: typer.Context, name: _PublicationName) -> None:
    """List a publication's versions.

    Example: ``tai publications versions docs``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/publications/{seg(name)}/versions")
    if ctx_obj.json_output:
        print_json(data)
        return
    rows = [{**row, "source": row["body"].get("source")} for row in data]
    print_records(rows, ["version", "source", "is_live", "is_test", "preview_address"], json_output=False)


@app.command("get-version")
@covers(("GET", "/api/publications/{name}/versions/{version}"))
def get_version(ctx: typer.Context, name: _PublicationName, version: _Version) -> None:
    """Show one version of a publication.

    Example: ``tai publications get-version docs 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/publications/{seg(name)}/versions/{seg(version)}")
    emit_result(ctx_obj, data)


def _refuse_all_but_one_source(
    session: str | None, path: str | None, stored: str | None, file: list[Path] | None, folder: Path | None
) -> None:
    """Refuse a publish that names no source, or more than one; a session and a path are one source."""
    if sum(bool(source) for source in (session, stored, file, folder)) != 1:
        raise typer.BadParameter(
            "give one source: --session with --path, --stored, --file or --folder",
            param_hint="--session/--stored/--file/--folder",
        )
    if (session is None) != (path is None):
        raise typer.BadParameter("--session and --path go together", param_hint="--session/--path")


@app.command("publish")
@covers(("POST", "/api/publications/{name}/versions"))
def publish_version(
    ctx: typer.Context,
    name: _PublicationName,
    session: Annotated[
        str | None, typer.Option("--session", help="Publish from this session's workspace, what --path names.")
    ] = None,
    path: Annotated[
        str | None, typer.Option("--path", help="The folder or the file of the session's workspace to publish.")
    ] = None,
    stored: Annotated[
        str | None, typer.Option("--stored", help="Publish this stored file, or the files of this stored folder.")
    ] = None,
    file: Annotated[
        list[Path] | None, typer.Option("--file", help="Publish this local file, at its name; repeat for more.")
    ] = None,
    folder: Annotated[
        Path | None, typer.Option("--folder", help="Publish this local folder's files, at their paths below it.")
    ] = None,
    not_live: Annotated[
        bool,
        typer.Option("--not-live", help="Leave visitors on the live version; see this one at its preview address."),
    ] = False,
    kind: Annotated[
        str | None, typer.Option("--kind", help="files or app: what to make of a name no publication holds.")
    ] = None,
    start: Annotated[
        str | None, typer.Option("--start", help="An app's start command; the live version's without it.")
    ] = None,
    port: Annotated[
        int | None, typer.Option("--port", help="The port an app listens on; the live version's without it.")
    ] = None,
) -> None:
    r"""Publish a new version, from exactly one source; a new name makes the publication.

    Example: ``tai publications publish docs --kind files \
    --folder ./site``
    """
    _refuse_all_but_one_source(session, path, stored, file, folder)
    options = compact({"live": False if not_live else None, "kind": kind, "start": start, "port": port})
    files = named_files(file) if file else []
    if folder is not None:
        files = folder_files(folder, param_hint="--folder")
    route = f"/api/publications/{seg(name)}/versions"
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        if files:
            data = _upload(client, route, options, files)
        else:
            data = client.post(route, json={**compact({"session": session, "path": path, "stored": stored}), **options})
    if ctx_obj.json_output:
        print_json(data)
        return
    emit_result(ctx_obj, {field: data[field] for field in ("version", "address", "preview_address")})


def _upload(client: ApiClient, route: str, options: Mapping[str, Any], files: Sequence[UploadFile]) -> Any:
    """Send the files and the options as one form, and return the answer's ``data``."""
    # An ordinary part is a text: a yes or no and a number as JSON writes them.
    fields = {name: value if isinstance(value, str) else json.dumps(value) for name, value in options.items()}
    parts = [("file", file) for file in files]
    try:
        return client.request_raw("POST", route, files=parts, fields=fields).json()["data"]
    except OSError as exc:
        raise local_failure(exc) from exc


@app.command("go-live")
@covers(("POST", "/api/publications/{name}/live"))
def go_live(ctx: typer.Context, name: _PublicationName, version: _Version) -> None:
    """Make a version of a publication, older or newer, the live one.

    Example: ``tai publications go-live docs 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/publications/{seg(name)}/live", json={"version": version})
    emit_result(ctx_obj, data)


@app.command("rename")
@covers(("POST", "/api/publications/{name}/rename"))
def rename_publication(
    ctx: typer.Context,
    name: _PublicationName,
    new_name: Annotated[str, typer.Argument(help="The publication's new name.")],
) -> None:
    """Rename a publication; its address changes with its name.

    Example: ``tai publications rename docs handbook``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/publications/{seg(name)}/rename", json={"new_name": new_name})
    emit_result(ctx_obj, data)


@app.command("settings")
@covers(("PUT", "/api/publications/{name}/settings"))
def save_settings(
    ctx: typer.Context,
    name: _PublicationName,
    body: Annotated[
        str,
        typer.Option(
            "--body",
            help="A JSON object of the settings to save: any of tools, runs_as, domain, sandbox_profile and target. "
            "null clears runs_as, domain or sandbox_profile, an empty list clears tools; one left out stays as it is.",
        ),
    ],
) -> None:
    r"""Save settings of a publication.

    Example: ``tai publications settings docs \
    --body '{"domain":"docs.example.com"}'``
    """
    settings = parse_json_object(body, param_hint="--body")
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/publications/{seg(name)}/settings", json=settings)
    emit_result(ctx_obj, data)


@app.command("app")
@covers(("GET", "/api/publications/{name}/app"))
def show_app(ctx: typer.Context, name: _PublicationName) -> None:
    """Show the state and the start output of an app's live and test sandboxes.

    Example: ``tai publications app board``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/publications/{seg(name)}/app")
    if ctx_obj.json_output:
        print_json(data)
        return
    columns = ["lane", "state", "version", "held_version", "held_profile", "started_at", "start_error"]
    print_records([{"lane": lane, **data[lane]} for lane in _LANES], columns, json_output=False)
    for lane in _LANES:
        output = data[lane].get("start_output")
        if output:
            write_text(f"\n{lane} start output:\n{output}")


@app.command("info")
@covers(("GET", "/api/publishing"))
def publishing_info(ctx: typer.Context) -> None:
    """Show the publish domain, where it is set, and the page kinds there are.

    Example: ``tai publications info``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/publishing")
    emit_result(ctx_obj, data)


register_sharing_commands(
    app,
    group="publications",
    noun_with_article="a publication",
    path="/api/publications/{name}",
    argument_help="Publication name.",
)
