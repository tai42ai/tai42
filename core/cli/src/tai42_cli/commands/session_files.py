"""``tai session files`` — put a file or a folder into a session's workspace, get one out, list a directory.

A folder travels as a tar rooted at its content (``Content-Type: application/x-tar``); the skills
folder put at the kind's ``skills_path`` is a put of a folder.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Annotated

import typer

from tai42_cli.commands._common import app_context, covers, emit_records, emit_result, seg, subpath

app = typer.Typer(name="files", help="Move files between you and a session's workspace.", no_args_is_help=True)

_TAR = "application/x-tar"


def _route(session_id: str, path: str) -> str:
    return f"/api/sessions/{seg(session_id)}/files/{subpath(path) if path else ''}"


def _tar_of(folder: Path) -> bytes:
    """``folder`` as a tar rooted at its content."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for child in sorted(folder.iterdir()):
            archive.add(child, arcname=child.name)
    return buffer.getvalue()


@app.command("put")
@covers(("PUT", "/api/sessions/{session_id}/files/{path:path}"))
def put_file(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    local: Annotated[Path, typer.Argument(help="The local file or folder to put.", exists=True)],
    path: Annotated[str, typer.Argument(help="The workspace path it lands at.")],
) -> None:
    """Put a local file, or a folder as a tar, at a workspace path and print what landed.

    Example: ``tai session files put <id> ./skills .skills``
    """
    ctx_obj = app_context(ctx)
    content = _tar_of(local) if local.is_dir() else local.read_bytes()
    headers = {"Content-Type": _TAR if local.is_dir() else "application/octet-stream"}
    with ctx_obj.client() as client:
        response = client.request_raw("PUT", _route(session_id, path), content=content, headers=headers)
    emit_result(ctx_obj, response.json()["data"])


@app.command("get")
@covers(("GET", "/api/sessions/{session_id}/files/{path:path}"))
def get_file(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    path: Annotated[str, typer.Argument(help="The workspace path to get.")],
    local: Annotated[Path, typer.Argument(help="The local file to write, or the folder a directory unpacks into.")],
    directory: Annotated[bool, typer.Option("--dir", help="Get a directory and unpack it into LOCAL.")] = False,
) -> None:
    """Get a workspace file into a local file, or a directory (``--dir``) into a local folder.

    Example: ``tai session files get <id> report.md ./report.md``
    """
    ctx_obj = app_context(ctx)
    accept = _TAR if directory else "application/octet-stream"
    with ctx_obj.client() as client:
        response = client.request_raw("GET", _route(session_id, path), headers={"Accept": accept})
    if directory:
        local.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(response.content)) as archive:
            archive.extractall(local, filter="data")
    else:
        local.write_bytes(response.content)
    typer.echo(f"{path} -> {local}")


@app.command("list")
@covers(("GET", "/api/sessions/{session_id}/files/{path:path}"))
def list_files(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    path: Annotated[str, typer.Argument(help="The workspace directory; its root without one.")] = "",
) -> None:
    """List a workspace directory: each entry's name, kind, bytes and modified time.

    Example: ``tai session files list <id> .skills``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        response = client.request_raw("GET", _route(session_id, path), headers={"Accept": "application/json"})
    emit_records(ctx_obj, response.json()["data"]["entries"], ["name", "kind", "bytes", "modified_at"])


__all__ = ["app"]
