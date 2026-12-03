"""``tai session`` — open a session of an agent, attach to it, send it input, stop, close, move, fork and rewind it.

Thin wrappers over the ``/api/sessions*`` routes. ``attach`` is the event stream plus input and stop:
each typed line is sent as an input, ``Ctrl-C`` once stops the running turn and twice detaches (the
session goes on), and a typed line the server refuses prints its text; a connection that opened and
dropped once the run printed an event reconnects from the last event printed (one that drops before
any is the command's error), a connection the command cannot make ends it with the error's text, and
a refusal of the resume point prints the server's text and ends the command.
Every attach replays the log from its start.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

from tai42_cli.client import ApiError, ConflictError
from tai42_cli.commands import session_files
from tai42_cli.commands._common import app_context, compact, covers, emit_records, emit_result, seg
from tai42_cli.render import strip_control

app = typer.Typer(name="session", help="Open, attach to and drive sessions of agents.", no_args_is_help=True)
app.add_typer(session_files.app, name="files")


@app.command("open")
@covers(("POST", "/api/sessions"))
def open_session(
    ctx: typer.Context,
    agent: Annotated[str, typer.Argument(help="The agent template to open a session of.")],
    version: Annotated[int | None, typer.Option("--version", help="The template version; the newest without.")] = None,
    keep_running: Annotated[
        bool, typer.Option("--keep-running", help="Keep the engine up between turns (the template's default without).")
    ] = False,
) -> None:
    """Open a session of an agent and print its id.

    Example: ``tai session open assistant --keep-running``
    """
    ctx_obj = app_context(ctx)
    body = compact({"agent": agent, "agent_version": version, "keep_running": True if keep_running else None})
    with ctx_obj.client() as client:
        data = client.post("/api/sessions", json=body)
    typer.echo(data["id"])


@app.command("list")
@covers(("GET", "/api/sessions"))
def list_sessions(
    ctx: typer.Context,
    state: Annotated[str | None, typer.Option("--state", help="Only the sessions in this state.")] = None,
    agent: Annotated[str | None, typer.Option("--agent", help="Only the sessions of this agent template.")] = None,
) -> None:
    """List your sessions, newest first, each with its state and its compute.

    Example: ``tai session list --state idle``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/sessions", params=compact({"state": state, "agent": agent}))
    emit_records(ctx_obj, data, route=("GET", "/api/sessions"))


@app.command("get")
@covers(("GET", "/api/sessions/{session_id}"))
def get_session(ctx: typer.Context, session_id: Annotated[str, typer.Argument(help="Session id.")]) -> None:
    """Get a session's record, its compute and its usage.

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
    text: Annotated[str | None, typer.Argument(help="The input's text.")] = None,
    attach: Annotated[
        list[Path] | None,
        typer.Option(
            "--attach", help="A local file uploaded through the media door and attached; repeatable.", exists=True
        ),
    ] = None,
) -> None:
    """Send an input to a session: it starts a turn, or queues behind the running one.

    Each ``--attach`` file is uploaded first (``POST /api/media``) and the input carries its media id.

    Example: ``tai session input <id> "what is in this?" --attach ./shot.png``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        attachments = [
            client.request_raw("POST", "/api/media", files={"file": (path.name, path.read_bytes())}).json()["data"][
                "media_id"
            ]
            for path in attach or []
        ]
        data = client.post(
            f"/api/sessions/{seg(session_id)}/input", json=compact({"text": text, "attachments": attachments or None})
        )
    emit_result(ctx_obj, data)


@app.command("stop")
@covers(("POST", "/api/sessions/{session_id}/stop"))
def stop_session(ctx: typer.Context, session_id: Annotated[str, typer.Argument(help="Session id.")]) -> None:
    """Stop the turn running or waiting now.

    Example: ``tai session stop <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/stop")
    emit_result(ctx_obj, data)


@app.command("close")
@covers(("POST", "/api/sessions/{session_id}/close"))
def close_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    force: Annotated[bool, typer.Option("--force", help="Stop the running turn and end the open work.")] = False,
) -> None:
    """Close a session and print the record the route answers (``closing``, or the close pending).

    Example: ``tai session close <id> --force``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/close", json={"force": force})
    emit_result(ctx_obj, data)


@app.command("agent-version")
@covers(("POST", "/api/sessions/{session_id}/agent-version"))
def move_version(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    version: Annotated[int | None, typer.Argument(help="The version to move to; the newest without.")] = None,
) -> None:
    """Move a session to a version of its agent (an older one is the rollback).

    Example: ``tai session agent-version <id> 3``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/agent-version", json=compact({"version": version}))
    emit_result(ctx_obj, data)


@app.command("rewind")
@covers(("POST", "/api/sessions/{session_id}/rewind"))
def rewind_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    turn: Annotated[int, typer.Argument(help="The turn the session resumes from before.")],
) -> None:
    """Rewind a session to before a turn and print the record the route answers (the rewind pending).

    Example: ``tai session rewind <id> 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/rewind", json={"turn": turn})
    emit_result(ctx_obj, data)


@app.command("fork")
@covers(("POST", "/api/sessions/{session_id}/fork"))
def fork_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    turn: Annotated[
        int | None, typer.Argument(help="The turn the fork's point is before; none for the conversation now.")
    ] = None,
) -> None:
    """Fork a session into a new one and print the new session's id (its open pending on this one's holder).

    Example: ``tai session fork <id> 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/sessions/{seg(session_id)}/fork", json=compact({"turn": turn}))
    typer.echo(data["id"])


def _render(data: str) -> str:
    frame: dict[str, Any] = json.loads(data)
    return strip_control(json.dumps(frame))


def _send_lines(ctx: typer.Context, session_id: str) -> None:
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        for line in sys.stdin:
            text = line.rstrip("\n")
            if not text:
                continue
            try:
                client.post(f"/api/sessions/{seg(session_id)}/input", json={"text": text})
            except (ApiError, httpx.TransportError) as exc:
                typer.echo(str(exc), err=True)


@app.command("attach")
@covers(("GET", "/api/sessions/{session_id}/events"))
def attach_session(ctx: typer.Context, session_id: Annotated[str, typer.Argument(help="Session id.")]) -> None:
    """Print a session's events from its start; each typed line is an input, Ctrl-C stops, twice detaches.

    Example: ``tai session attach <id>``
    """
    ctx_obj = app_context(ctx)
    threading.Thread(target=_send_lines, args=(ctx, session_id), daemon=True).start()
    last_seq: int | None = None
    interrupted = False
    while True:
        headers = {} if last_seq is None else {"Last-Event-ID": str(last_seq)}
        try:
            with (
                ctx_obj.client() as client,
                client.open_stream("GET", f"/api/sessions/{seg(session_id)}/events", headers=headers) as frames,
            ):
                try:
                    for _event, data in frames:
                        seq = json.loads(data).get("seq")
                        if seq is not None:
                            last_seq = int(seq)
                        typer.echo(_render(data))
                except httpx.TransportError:
                    if last_seq is None:
                        raise
                    continue
        except KeyboardInterrupt:
            if interrupted:
                return
            interrupted = True
            _stop(ctx_obj, session_id)
        except ConflictError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        else:
            return


def _stop(ctx_obj: Any, session_id: str) -> None:
    try:
        with ctx_obj.client() as client:
            client.post(f"/api/sessions/{seg(session_id)}/stop")
    except ApiError as exc:
        typer.echo(str(exc), err=True)


__all__ = ["app"]
