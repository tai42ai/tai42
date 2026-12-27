"""``tai session files`` — put a file or a directory into a session's workspace, get one out, list a directory.

A directory travels as a tar rooted at its content (``Content-Type: application/x-tar``), both ways. Every
transfer is streamed, never held whole.
"""

from __future__ import annotations

import stat
import tarfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Annotated

import typer

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    seg,
    subpath,
    unreadable_path,
)
from tai42_cli.commands._directory_tar import CHUNK_BYTES, tar_chunks, unpack_tar
from tai42_cli.render import print_json, write_text

app = typer.Typer(name="files", help="Move files between you and a session's workspace.", no_args_is_help=True)

_TAR = "application/x-tar"

#: What a get takes: a file's bytes, or a directory's tar.
_GET_TYPES = f"application/octet-stream, {_TAR}"


def _route(session_id: str, path: str) -> str:
    return f"/api/sessions/{seg(session_id)}/files/{subpath(path) if path else ''}"


def _file_chunks(local: Path) -> Iterator[bytes]:
    with local.open("rb") as file:
        while chunk := file.read(CHUNK_BYTES):
            yield chunk


def _failed(exc: Exception) -> typer.Exit:
    """Print what failed locally, a workspace's own names among its words, and give the command's exit."""
    write_text(f"Error: {exc}", err=True)
    return typer.Exit(1)


@app.command("put")
@covers(("PUT", "/api/sessions/{session_id}/files/{path:path}"))
def put_file(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    local: Annotated[Path, typer.Argument(help="The local file or directory to put.")],
    path: Annotated[str, typer.Argument(help="The workspace path it lands at.")],
) -> None:
    """Copy a file or a directory into the session's workspace, at the path given.

    Example: ``tai session files put <id> ./skills .skills``
    """
    ctx_obj = app_context(ctx)
    try:
        directory = stat.S_ISDIR(local.stat().st_mode)
    except OSError as exc:
        raise unreadable_path(local, exc, param_hint="LOCAL") from exc
    content = tar_chunks(local) if directory else _file_chunks(local)
    headers = {"Content-Type": _TAR if directory else "application/octet-stream"}
    try:
        with ctx_obj.client() as client:
            response = client.request_raw("PUT", _route(session_id, path), content=content, headers=headers)
    except OSError as exc:
        raise _failed(exc) from exc
    emit_result(ctx_obj, response.json()["data"])


@app.command("get")
@covers(("GET", "/api/sessions/{session_id}/files/{path:path}"))
def get_file(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    path: Annotated[str, typer.Argument(help="The workspace path to get.")],
    local: Annotated[
        Path | None,
        typer.Argument(
            help="The local file to write, or the directory a directory's content lands in; the path's name here "
            "without one, needed for the whole workspace."
        ),
    ] = None,
) -> None:
    """Copy a file or a directory out of the session's workspace.

    Example: ``tai session files get <id> report.md ./report.md``
    """
    if local is None:
        name = PurePosixPath(path).name
        if not name:
            raise typer.BadParameter(
                "the whole workspace has no name of its own: give the local directory it lands in", param_hint="LOCAL"
            )
        local = Path(name)
    ctx_obj = app_context(ctx)
    headers = {"Accept": _GET_TYPES}
    try:
        with ctx_obj.client() as client, client.open_raw("GET", _route(session_id, path), headers=headers) as response:
            if response.headers.get("content-type", "").split(";", 1)[0].strip() == _TAR:
                local.mkdir(parents=True, exist_ok=True)
                unpack_tar(response.iter_bytes(tarfile.RECORDSIZE), local)
            else:
                with local.open("wb") as file:
                    for chunk in response.iter_bytes():
                        file.write(chunk)
    except (tarfile.TarError, OSError) as exc:
        raise _failed(exc) from exc
    if ctx_obj.json_output:
        print_json({"path": path, "local": str(local)})
    else:
        write_text(f"{path} -> {local}")


@app.command("list")
@covers(("GET", "/api/sessions/{session_id}/files/{path:path}"))
def list_files(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    path: Annotated[str, typer.Argument(help="The workspace directory; its root without one.")] = "",
) -> None:
    """List a directory of the session's workspace.

    Example: ``tai session files list <id> .skills``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        response = client.request_raw("GET", _route(session_id, path), headers={"Accept": "application/json"})
    emit_records(ctx_obj, response.json()["data"]["entries"], ["name", "kind", "bytes", "modified_at"])


__all__ = ["app"]
