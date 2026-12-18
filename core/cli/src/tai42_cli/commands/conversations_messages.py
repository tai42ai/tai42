"""``tai conversations`` answer-record commands — read one record, search a route's records, list the failed ones."""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import PageCursor, app_context, covers, emit_records, emit_result, seg

app = typer.Typer()


@app.command("get-message")
@covers(("GET", "/api/conversations/{route_name}/messages/{message_id}"))
def get_message(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    message_id: Annotated[str, typer.Argument(help="Answer record message id (uuid4).")],
) -> None:
    """Read one conversation answer record.

    Read by the route's owner and those it is shared with, and on an api-door route by the
    principal the record's address names, a linked person's records included. The route's owner
    gets the whole record; every other reader the caller-safe projection, with the internal error
    detail withheld.

    Example: ``tai conversations get-message chat-line 4f1c...``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/messages/{seg(message_id)}")
    emit_result(ctx_obj, data)


@app.command("search")
@covers(("GET", "/api/conversations/{route_name}/messages/search"))
def search_messages(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    q: Annotated[str, typer.Option("--q", help="The text to search the route's records for.")],
    cursor: PageCursor = None,
    page_size: Annotated[int, typer.Option("--page-size", help="Records per page (capped server-side).")] = 50,
) -> None:
    """Search a route's answer records by text, across all its threads.

    Read by the route's owner and those it is shared with; the owner gets whole records, a
    sharee the caller-safe projection. Matches an inbound message or an
    answer containing ``q``. A bounded server-side scan, so a page that spent its budget
    reports ``truncated: true`` (matches may lie beyond it).

    Example: ``tai conversations search chat-line --q widget``
    """
    ctx_obj = app_context(ctx)
    params: dict = {"q": q, "page_size": page_size}
    if cursor is not None:
        params["cursor"] = cursor
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/messages/search", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/{route_name}/messages/search"))


@app.command("failed")
@covers(("GET", "/api/conversations/messages/failed"))
def list_failed(ctx: typer.Context) -> None:
    """List answer records whose delivery ended failed on the routes you read.

    A record of a route you own comes whole, one of a route shared with you as the caller-safe
    projection.

    Example: ``tai conversations failed``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/conversations/messages/failed")
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/messages/failed"))
