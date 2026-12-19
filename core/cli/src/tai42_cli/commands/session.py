"""``tai session`` — open a session of an agent, attach to it, send it input, stop, close, move, fork and rewind it.

Thin wrappers over the ``/api/sessions*`` routes.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

import typer

from tai42_cli.commands import session_attach, session_files
from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_result,
    read_bytes_file,
    read_stdin_text,
    seg,
)
from tai42_cli.context import AppContext
from tai42_cli.render import print_json, print_records

app = typer.Typer(name="session", help="Open, attach to and drive sessions of agents.", no_args_is_help=True)
app.add_typer(session_files.app, name="files")

#: The list's table; ``--json`` holds the whole records.
_LIST_COLUMNS = (
    "id",
    "origin_key",
    "forked_from",
    "agent",
    "agent_version",
    "state",
    "compute",
    "opened_at",
    "last_turn_at",
)


def _emit_new_session(ctx_obj: AppContext, record: Mapping[str, Any]) -> None:
    """The new session's id alone, for a script to capture, or its record under ``--json``."""
    if ctx_obj.json_output:
        print_json(record)
    else:
        typer.echo(record["id"])


@app.command("open")
@covers(("POST", "/api/sessions"))
def open_session(
    ctx: typer.Context,
    agent: Annotated[str, typer.Argument(help="The agent to open a session of.")],
    version: Annotated[
        int | None, typer.Option("--version", help="The agent's version; the active one without.")
    ] = None,
    keep_running: Annotated[
        bool | None,
        typer.Option(
            "--keep-running/--no-keep-running",
            help="Keep the engine up between turns, or not; the agent's default without either.",
        ),
    ] = None,
) -> None:
    """Open a session from an agent; prints its id.

    Example: ``tai session open assistant --keep-running``
    """
    ctx_obj = app_context(ctx)
    body = compact({"agent": agent, "agent_version": version, "keep_running": keep_running})
    with ctx_obj.client() as client:
        data = client.post("/api/sessions", json=body)
    _emit_new_session(ctx_obj, data)


@app.command("list")
@covers(("GET", "/api/sessions"))
def list_sessions(
    ctx: typer.Context,
    state: Annotated[str | None, typer.Option("--state", help="Only the sessions in this state.")] = None,
    agent: Annotated[str | None, typer.Option("--agent", help="Only the sessions of this agent.")] = None,
) -> None:
    """List your sessions.

    Example: ``tai session list --state idle``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/sessions", params=compact({"state": state, "agent": agent}))
    if ctx_obj.json_output:
        print_json(data)
        return
    rows = [{**row, "origin_key": (row.get("origin") or {}).get("key")} for row in data["items"]]
    print_records(rows, _LIST_COLUMNS, json_output=False)


@app.command("get")
@covers(("GET", "/api/sessions/{session_id}"))
def get_session(ctx: typer.Context, session_id: Annotated[str, typer.Argument(help="Session id.")]) -> None:
    """Show a session: its record, compute and usage.

    Example: ``tai session get <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/sessions/{seg(session_id)}")
    emit_result(ctx_obj, data)


@app.command("input")
@covers(("POST", "/api/sessions/{session_id}/input"), ("POST", "/api/media"))
def send_input(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    text: Annotated[str | None, typer.Argument(help="The message's text; '-' reads it from stdin.")] = None,
    attach: Annotated[
        list[Path] | None,
        typer.Option("--attach", help="An image or a document to upload and attach; repeatable.", dir_okay=False),
    ] = None,
) -> None:
    """Send a message to a session, with images or documents attached.

    Each file is uploaded first; one the server refuses ends the command with nothing sent.

    Example: ``tai session input <id> "what is in this?" --attach ./shot.png``
    """
    ctx_obj = app_context(ctx)
    if text == "-":
        text = read_stdin_text(param_hint="TEXT")
    files = [(path.name, read_bytes_file(path, param_hint="--attach")) for path in attach or []]
    with ctx_obj.client() as client:
        attachments = [
            client.request_raw("POST", "/api/media", files={"file": file}).json()["data"]["media_id"] for file in files
        ]
        data = client.post(
            f"/api/sessions/{seg(session_id)}/input", json=compact({"text": text, "attachments": attachments or None})
        )
    emit_result(ctx_obj, data)


@app.command("stop")
@covers(("POST", "/api/sessions/{session_id}/stop"))
def stop_session(ctx: typer.Context, session_id: Annotated[str, typer.Argument(help="Session id.")]) -> None:
    """Stop the running or waiting turn of a session.

    Example: ``tai session stop <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/stop")
    emit_result(ctx_obj, data)


_CLOSE_HELP = (
    "Close a session: its workspace is removed, its history stays. A running turn or open background work refuses the "
    "close unless --force.\n\n"
    "Example: ``tai session close <id> --force``"
)


@app.command("close", help=_CLOSE_HELP)
@covers(("POST", "/api/sessions/{session_id}/close"))
def close_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    force: Annotated[bool, typer.Option("--force", help="Stop the running turn and end the open work.")] = False,
) -> None:
    """Post the close and emit the record; the command's help is ``_CLOSE_HELP``."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/close", json={"force": force})
    emit_result(ctx_obj, data)


@app.command("agent-version")
@covers(("POST", "/api/sessions/{session_id}/agent-version"))
def move_version(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    version: Annotated[int | None, typer.Argument(metavar="[N]", help="The version to move to.")] = None,
) -> None:
    """Move a session to a version of its agent (the active one without n; an older n rolls back).

    Example: ``tai session agent-version <id> 3``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/agent-version", json=compact({"version": version}))
    emit_result(ctx_obj, data)


_REWIND_HELP = (
    "Rewind a session to before a turn: the turns from it on leave the conversation and stay in the history; the files "
    "go back where the agent's checkpointing is on.\n\n"
    "Example: ``tai session rewind <id> 2``"
)


@app.command("rewind", help=_REWIND_HELP)
@covers(("POST", "/api/sessions/{session_id}/rewind"))
def rewind_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    turn: Annotated[int, typer.Argument(help="The turn the session resumes from before.")],
) -> None:
    """Post the rewind and emit the record; the command's help is ``_REWIND_HELP``."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/rewind", json={"turn": turn})
    emit_result(ctx_obj, data)


_FORK_HELP = (
    "Fork a session: open a new one of the same agent from the conversation as it stands, or from before a turn, with "
    "the conversation up to that point and a copy of the workspace; prints the new id.\n\n"
    "Example: ``tai session fork <id> 2``"
)


@app.command("fork", help=_FORK_HELP)
@covers(("POST", "/api/sessions/{session_id}/fork"))
def fork_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    turn: Annotated[
        int | None, typer.Argument(help="The turn the fork's point is before; none for the conversation now.")
    ] = None,
) -> None:
    """Post the fork and emit the new session; the command's help is ``_FORK_HELP``."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/fork", json=compact({"turn": turn}))
    _emit_new_session(ctx_obj, data)


session_attach.register(app)


__all__ = ["app"]
