"""``tai jq-library`` — install the jq library files (``/api/jq-library/files``).

The jq library is the set of ``.jq`` files whose defs every jq program may call by name.
``put --dir`` sends every ``*.jq`` file under a directory tree, keyed by its path relative
to the tree: the sent set becomes the library files as a whole, and the server answers
which files it wrote, which it deleted and how many it kept unchanged.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Annotated

import typer

from tai42_cli.commands._common import app_context, covers, emit_result, read_text_file, unreadable_path

app = typer.Typer(name="jq-library", help="Manage the jq library files.", no_args_is_help=True)


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _library_files(tree: Path) -> dict[str, str]:
    """Every ``*.jq`` file under ``tree``, keyed by its ``/``-separated path relative to it.

    The sent set replaces the library whole, so a folder or a ``*.jq`` entry of the tree that cannot be read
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
    """Replace the jq library files with every *.jq file under a directory tree."""
    ctx_obj = app_context(ctx)
    files = _library_files(directory)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.put("/api/jq-library/files", json={"files": files}))
