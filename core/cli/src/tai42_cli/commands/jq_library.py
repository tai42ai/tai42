"""``tai jq-library`` — read, write and share the jq library files (``/api/jq-library/files``).

A jq library file holds defs that the jq programs of its owner, and of those it is shared
with, call by name. ``put --dir`` sends every ``*.jq`` file under a directory tree, keyed by
its path relative to the tree: the sent set becomes the caller's own files as a whole, and
the server answers which files it wrote, which it deleted and how many it kept unchanged.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Annotated

import typer

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    read_text_file,
    subpath,
    unreadable_path,
)
from tai42_cli.commands._sharing import register_sharing_commands
from tai42_cli.render import write_exact

app = typer.Typer(name="jq-library", help="Manage the jq library files.", no_args_is_help=True)


@app.command("list")
@covers(("GET", "/api/jq-library/files"))
def list_jq_library_files(ctx: typer.Context) -> None:
    """List the jq library files in your reach, each with its key and its owner."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/jq-library/files")
    emit_records(ctx_obj, data, ["key", "owner", "owner_display_name", "enabled"])


@app.command("get")
def get_jq_library_file(ctx: typer.Context, key: Annotated[str, typer.Argument(help="The file's key.")]) -> None:
    """Print a jq library file: your own as you typed it, another's as the copy the library runs."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/jq-library/files")
    file = next((file for file in data if file["key"] == key), None)
    if file is None:
        raise typer.BadParameter(f"unknown jq library file: {key!r}")
    if ctx_obj.json_output:
        emit_result(ctx_obj, file)
        return
    text = file["text"] if file["source"] is None else file["source"]
    write_exact(text.encode("utf-8"))


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _library_files(tree: Path) -> dict[str, str]:
    """Every ``*.jq`` file under ``tree``, keyed by its ``/``-separated path relative to it.

    The sent set replaces the caller's files whole, so a folder or a ``*.jq`` entry of the tree that cannot be read
    refuses the put.
    """
    try:
        paths = sorted(
            Path(folder, name)
            for folder, _folders, names in os.walk(tree, onerror=_raise_walk_error)
            for name in names
            if name.endswith(".jq")
        )
    except OSError as exc:
        raise unreadable_path(tree, exc, param_hint="--dir") from exc
    files: dict[str, str] = {}
    for path in paths:
        try:
            mode = path.stat().st_mode
        except OSError as exc:
            raise unreadable_path(path, exc, param_hint="--dir") from exc
        if stat.S_ISREG(mode):
            files[path.relative_to(tree).as_posix()] = read_text_file(path, param_hint="--dir")
    return files


@app.command("put")
@covers(("PUT", "/api/jq-library/files"))
def put_jq_library_files(
    ctx: typer.Context,
    directory: Annotated[
        Path,
        typer.Option(
            "--dir",
            help="The directory tree holding the library files; every *.jq file under it is sent, "
            "keyed by its path relative to the tree.",
            file_okay=False,
            dir_okay=True,
            readable=True,
        ),
    ],
) -> None:
    """Replace your own jq library files with every *.jq file under a directory tree."""
    ctx_obj = app_context(ctx)
    files = _library_files(directory)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.put("/api/jq-library/files", json={"files": files}))


register_sharing_commands(
    app,
    group="jq-library",
    noun_with_article="a jq library file",
    path="/api/jq-library/files/{key:path}",
    argument_help="The file's key.",
    encode=subpath,
)
