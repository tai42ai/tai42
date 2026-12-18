"""``tai conversations`` thread commands — list, read, send into, set the mode of and forget a thread."""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import PageCursor, app_context, covers, emit_records, emit_result, seg

app = typer.Typer()


@app.command("threads")
@covers(("GET", "/api/conversations/{route_name}/threads"))
def list_threads(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    cursor: PageCursor = None,
    page_size: Annotated[int, typer.Option("--page-size", help="Threads per page (capped server-side).")] = 50,
    status: Annotated[
        str | None,
        typer.Option("--status", help="Keep only threads whose newest record's delivery_status is this one."),
    ] = None,
    address: Annotated[
        str | None,
        typer.Option("--address", help="Keep only threads whose id client-address suffix contains this substring."),
    ] = None,
) -> None:
    """List a route's conversation threads, newest activity first.

    Read by the route's owner and those it is shared with. ``--status`` and ``--address``
    filter the listing with a bounded server-side scan; a page that spent its scan budget
    reports ``truncated: true`` (matches may lie beyond it). An unknown ``--status`` is
    refused (400).

    Example: ``tai conversations threads chat-line --status failed``
    """
    ctx_obj = app_context(ctx)
    params: dict = {"page_size": page_size}
    if cursor is not None:
        params["cursor"] = cursor
    if status is not None:
        params["status"] = status
    if address is not None:
        params["address"] = address
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/threads", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/{route_name}/threads"))


@app.command("transcript")
@covers(("GET", "/api/conversations/{route_name}/transcript"))
def get_transcript(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    thread_id: Annotated[str, typer.Argument(help="Thread id (e.g. bridge:chat-line:+15550001111).")],
    cursor: PageCursor = None,
    page_size: Annotated[int, typer.Option("--page-size", help="Records per page (capped server-side).")] = 50,
    order: Annotated[str, typer.Option("--order", help="Record order: 'asc' (oldest first) or 'desc'.")] = "asc",
    q: Annotated[
        str | None,
        typer.Option("--q", help="Keep only records whose inbound text or answer contains this substring."),
    ] = None,
) -> None:
    """Read one thread's transcript.

    Read by the route's owner and those it is shared with, and on an api-door route by the
    principal the thread's id names. The route's owner gets whole records; every other reader
    the caller-safe projection. An unknown thread, or a route out of reach, is a plain 404.

    ``--order asc`` (the default) reads oldest first; ``--order desc`` reads newest first,
    so the first page always holds the latest messages — the order a live tail wants. Each page
    reads on in that order from the cursor a prior page printed. ``--q`` filters to matching records with a bounded
    server-side scan; a page that spent its budget reports ``truncated: true``, and under
    ``--q`` a thread with no match reads as an empty page rather than a 404.

    The thread id rides the query string, so an api-door id — which carries a
    percent-encoded principal — reaches the door spelled exactly as the listing showed it.

    Example: ``tai conversations transcript chat-line bridge:chat-line:+15550001111``
    """
    ctx_obj = app_context(ctx)
    params: dict = {"thread_id": thread_id, "page_size": page_size, "order": order}
    if cursor is not None:
        params["cursor"] = cursor
    if q is not None:
        params["q"] = q
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/transcript", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/{route_name}/transcript"))


@app.command("send")
@covers(("POST", "/api/conversations/{route_name}/thread/messages"))
def send_message(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    thread_id: Annotated[str, typer.Argument(help="Thread id (e.g. bridge:chat-line:+15550001111).")],
    text: Annotated[str, typer.Option("--text", help="The message to send into the thread.")],
    address: Annotated[
        str | None,
        typer.Option("--address", help="Send target on a linked person's thread (one of the person's addresses)."),
    ] = None,
) -> None:
    """Send a message BY HAND into one thread, delivered as the route identity — no turn runs.

    Allowed in either mode and it never flips the mode. A route-keyed id must carry the
    route's ``bridge:<route_name>:`` prefix (else 400); a person thread not on the named route
    is a 404. ``--address`` picks the send target on a linked person's aggregated thread and
    must be one of the person's addresses; without it the target is the thread's newest
    record, and an empty person thread with no ``--address`` is a 400. A tool target reads the
    message at its next turn, in that turn's ``turn.unseen``.

    The thread id rides the body, so an api-door id — which carries a percent-encoded
    principal — reaches the door spelled exactly as the listing showed it.

    Example: ``tai conversations send chat-line bridge:chat-line:+15550001111 --text 'On it.'``
    """
    ctx_obj = app_context(ctx)
    body: dict = {"thread_id": thread_id, "text": text}
    if address is not None:
        body["address"] = address
    with ctx_obj.client() as client:
        data = client.post(f"/api/conversations/{seg(route_name)}/thread/messages", json=body)
    emit_result(ctx_obj, data)


@app.command("mode-get")
@covers(("GET", "/api/conversations/{route_name}/thread/mode"))
def get_mode(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    thread_id: Annotated[str, typer.Argument(help="Thread id (e.g. bridge:chat-line:+15550001111).")],
) -> None:
    """Show a thread's control mode and where it comes from.

    The mode is a per-thread override when one is set, otherwise the route's default.

    Example: ``tai conversations mode-get chat-line bridge:chat-line:+15550001111``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/thread/mode", params={"thread_id": thread_id})
    emit_result(ctx_obj, data)


@app.command("mode-set")
@covers(("PUT", "/api/conversations/{route_name}/thread/mode"))
def set_mode(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    thread_id: Annotated[str, typer.Argument(help="Thread id (e.g. bridge:chat-line:+15550001111).")],
    mode: Annotated[str, typer.Argument(help="Control mode: 'agent' or 'manual'.")],
) -> None:
    """Set a thread's control mode override.

    ``agent`` runs the target turn on the next inbound message; ``manual`` suppresses it so an
    operator answers by hand, while platform control turns (pairing, greeting) still run. The
    same write grant that forgets threads sets a thread's mode.

    Example: ``tai conversations mode-set chat-line bridge:chat-line:+15550001111 manual``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(
            f"/api/conversations/{seg(route_name)}/thread/mode", json={"thread_id": thread_id, "mode": mode}
        )
    emit_result(ctx_obj, data)


@app.command("delete-thread")
@covers(("DELETE", "/api/conversations/{route_name}/thread"))
def delete_thread(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    thread_id: Annotated[str, typer.Argument(help="Thread id, as the thread listing shows it.")],
    force: Annotated[
        bool,
        typer.Option("--force", help="Close the thread's session even while a turn runs or waits or work is open."),
    ] = False,
) -> None:
    """Forget one conversation thread so a later message on the same address starts afresh.

    What goes with the thread follows the route's target. An agent target's thread is closed with
    its session, as ``tai session close`` does — only the session's owner may, the close refused
    while a turn runs or waits or work is open unless ``--force``; a person thread's session on
    every route it spans is checked before any is closed, and nothing is closed or forgotten where
    a close is refused. A session target's thread is forgotten and the session stays open. A tool
    target's thread is forgotten, and with it the thread memory of a target that exposes
    ``thread``, as a model call does. Forgetting clears the thread's answer records and its thread
    indexes. It is absolute: a valid id on its own route always succeeds, reporting
    ``removed: 0`` when nothing was left to clear, never a 404. An id of another route is refused
    (400); a person thread not on the named route is a 404. A turn in flight on the thread is
    refused (409, retry once it drains). The same write grant that creates a route lets you delete
    routes and forget threads.

    The thread id rides the query string, so an api-door id — which carries a percent-encoded
    principal — reaches the door spelled exactly as the listing showed it.

    Example: ``tai conversations delete-thread chat-line <thread id> --force``
    """
    ctx_obj = app_context(ctx)
    params: dict[str, str | bool] = {"thread_id": thread_id}
    if force:
        params["force"] = True
    with ctx_obj.client() as client:
        data = client.delete(f"/api/conversations/{seg(route_name)}/thread", params=params)
    emit_result(ctx_obj, data)
