"""``tai backup`` — export and import server state.

Thin wrappers over the ``/api/backup/*`` routes. ``export`` streams the raw backup
document to stdout (redirect it to a file); ``import`` consumes exactly that file. A
section whose exporter failed is absent from the document and named under its
``errors`` map; ``export`` prints each one to stderr and exits 1.

The files of the publications travel apart from the document, as a tar: ``export-files``
writes it to a file and ``import-files`` sends one back, each streamed and never held whole.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Literal

import typer

from tai42_cli.commands._common import (
    app_context,
    covers,
    echo_stderr,
    emit_records,
    emit_result,
    local_failure,
    parse_json_value,
    print_download,
    read_text_file,
    unreadable_path,
)
from tai42_cli.render import write_text

app = typer.Typer(
    name="backup",
    help="Export and import server state.",
    no_args_is_help=True,
)


@app.command("sections")
@covers(("GET", "/api/backup/sections"))
def list_sections(ctx: typer.Context) -> None:
    """List the registered backup sections.

    Example: ``tai backup sections``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/backup/sections")
    emit_records(ctx_obj, data, route=("GET", "/api/backup/sections"))


def _stdout_is_terminal() -> bool:
    return os.isatty(1)


@app.command("export")
@covers(("POST", "/api/backup/export"))
def export_backup(
    ctx: typer.Context,
    section: Annotated[list[str], typer.Option("--section", help="A section to export (repeatable).")],
) -> None:
    """Export the named sections as a backup document (printed to stdout).

    Redirect stdout to save it: ``tai backup export --section access_control > backup.json``

    A section the server failed to export is left out of the document: the document is
    still printed, each failed section is named with its message on stderr, and the
    command exits 1.
    """
    ctx_obj = app_context(ctx)
    document = print_download(ctx_obj, "POST", "/api/backup/export", json_body={"sections": list(section)})
    errors: dict[str, str] = json.loads(document)["errors"]
    if errors and _stdout_is_terminal() and not document.endswith(b"\n"):
        # On a screen the errors follow the document; a redirected document stays the server's bytes.
        write_text("")
    for name, message in errors.items():
        echo_stderr(f"backup section {name!r} failed to export: {message}")
    if errors:
        raise typer.Exit(code=1)


@app.command("import")
@covers(("POST", "/api/backup/import"))
def import_backup(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(dir_okay=False, readable=True, help="A backup document file.")],
    section: Annotated[list[str], typer.Option("--section", help="A section to import (repeatable).")],
) -> None:
    """Import selected sections from a backup document file.

    Example: ``tai backup import backup.json --section access_control``

    After the report, each line a section carries for its reader is printed after the section's name.

    When any selected section reports an error, the command still prints all of this and exits 1.
    """
    ctx_obj = app_context(ctx)
    document = parse_json_value(read_text_file(file, param_hint="FILE"), param_hint="FILE")
    with ctx_obj.client() as client:
        data = client.post("/api/backup/import", json={"document": document, "sections": list(section)})
    emit_result(ctx_obj, data)
    if not ctx_obj.json_output:
        for name, report in data["sections"].items():
            for note in report["notes"]:
                write_text(f"{name}: {note}")
    if not data["ok"]:
        raise typer.Exit(code=1)


@app.command("export-files")
@covers(("GET", "/api/backup/publication-files"))
def export_publication_files(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(dir_okay=False, help="The local file to write the archive to.")],
) -> None:
    """Export the files of every publication's versions as a tar archive.

    Export the backup document first: every version it holds then has its files in the archive.

    Example: ``tai backup export-files publication-files.tar``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client, client.open_raw("GET", "/api/backup/publication-files") as response:
        try:
            with file.open("wb") as archive:
                for chunk in response.iter_bytes():
                    archive.write(chunk)
        except OSError as exc:
            raise local_failure(exc) from exc
    emit_result(ctx_obj, {"file": str(file)})


@app.command("import-files")
@covers(("POST", "/api/backup/publication-files"))
def import_publication_files(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(dir_okay=False, help="An archive export-files wrote.")],
    mode: Annotated[
        Literal["skip", "overwrite"],
        typer.Option("--mode", help="What to do with a file the server already holds: leave it, or write it again."),
    ] = "skip",
) -> None:
    r"""Import the files of publications' versions from a tar archive.

    Import the backup document first: the files are read once a publication names them.

    When the server refuses any entry, the command still prints the report and exits 1.

    Example: ``tai backup import-files publication-files.tar \
    --mode overwrite``
    """
    ctx_obj = app_context(ctx)
    try:
        archive = file.open("rb")
    except OSError as exc:
        raise unreadable_path(file, exc, param_hint="FILE") from exc
    with archive, ctx_obj.client() as client:
        response = client.request_raw(
            "POST",
            "/api/backup/publication-files",
            params={"mode": mode},
            content=archive,
            headers={"Content-Type": "application/x-tar"},
        )
    report = response.json()["data"]
    emit_result(ctx_obj, report)
    if report["refused"]:
        raise typer.Exit(code=1)
