"""``tai interactions`` — list, stream and answer pending interactions.

``list`` reads one page of the pending questions from ``GET /api/interactions``;
``pending`` reads the operator-only audit of PARKED (async) asks awaiting an answer
from ``GET /api/interactions/pending``, holding only the questions its caller may read, an
administrator's too; ``stream`` tails the inbox live (a tail-only add/answered/removed feed,
no backlog); ``answer`` posts a human answer; ``cancel`` withdraws a pending ask without
answering it.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import (
    PageCursor,
    app_context,
    covers,
    emit_records,
    emit_result,
    parse_json_value,
    seg,
    stream_frames,
)

app = typer.Typer(
    name="interactions",
    help="List, stream and answer pending interactions.",
    no_args_is_help=True,
)


@app.command("list")
@covers(("GET", "/api/interactions"))
def list_interactions(
    ctx: typer.Context,
    cursor: PageCursor = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Items per page (capped at 200).")] = None,
) -> None:
    """List the questions waiting for your answer.

    A question that cannot be read is named after them with why; ``tai interactions cancel`` ends it.

    Example: ``tai interactions list --page-size 50``
    """
    ctx_obj = app_context(ctx)
    params: dict[str, str] = {}
    if cursor is not None:
        params["cursor"] = cursor
    if page_size is not None:
        params["page_size"] = str(page_size)
    with ctx_obj.client() as client:
        data = client.get("/api/interactions", params=params or None)
    emit_records(
        ctx_obj,
        data,
        ["interaction_id", "question", "answer_format", "format_payload", "payload", "created_at", "timeout_at"],
        items_key="items",
    )
    if data.get("unreadable") and not ctx_obj.json_output:
        emit_result(ctx_obj, {"unreadable": data["unreadable"]})


@app.command("pending")
@covers(("GET", "/api/interactions/pending"))
def list_pending_interactions(
    ctx: typer.Context,
    limit: Annotated[
        int | None, typer.Option("--limit", help="Max parked asks to return, 1..1000 (default 500).")
    ] = None,
) -> None:
    """Print the parked (async) interactions awaiting an answer that you may read.

    The operator-only audit a watchdog reads to spot asks nearing or past their expiry.
    A question addressed to another person is left out, for an administrator too.

    Example: ``tai interactions pending --limit 100``
    """
    ctx_obj = app_context(ctx)
    params: dict[str, str] = {}
    if limit is not None:
        params["limit"] = str(limit)
    with ctx_obj.client() as client:
        data = client.get("/api/interactions/pending", params=params or None)
    emit_result(ctx_obj, data)


@app.command("stream")
@covers(("GET", "/api/interactions/stream"))
def stream_interactions(ctx: typer.Context) -> None:
    """Tail the interactions inbox live (add/answered/removed events).

    Example: ``tai interactions stream``
    """
    ctx_obj = app_context(ctx)
    stream_frames(ctx_obj, "GET", "/api/interactions/stream")


@app.command("answer")
@covers(("POST", "/api/interactions/{interaction_id}/answer"))
def answer_interaction(
    ctx: typer.Context,
    interaction_id: Annotated[str, typer.Argument(help="Interaction id.")],
    answer: Annotated[
        str | None, typer.Option("--answer", help="The answer value as JSON (a string, bool, object, ...).")
    ] = None,
    text: Annotated[
        str | None, typer.Option("--text", help="Your reply as plain text, read by the question's schema.")
    ] = None,
) -> None:
    """Answer a pending question: a value as JSON with --answer, or your reply as plain text with --text.

    Example: ``tai interactions answer i_123 --answer '"yes"'``
    """
    if (answer is None) == (text is None):
        raise typer.BadParameter("give one of --answer or --text", param_hint="--answer/--text")
    ctx_obj = app_context(ctx)
    body = {"answer": parse_json_value(answer, param_hint="--answer")} if answer is not None else {"answer_text": text}
    with ctx_obj.client() as client:
        data = client.post(f"/api/interactions/{seg(interaction_id)}/answer", json=body)
    emit_result(ctx_obj, data)


@app.command("cancel")
@covers(("POST", "/api/interactions/{interaction_id}/cancel"))
def cancel_interaction(
    ctx: typer.Context,
    interaction_id: Annotated[str, typer.Argument(help="Interaction id.")],
) -> None:
    """Cancel a pending question: withdraw it without answering.

    A run paused on it will not resume; a run that waits for the answer is told at once that it was
    cancelled, and goes on; a session's agent is told the question was withdrawn. A question already
    answered or already withdrawn is a conflict.

    Example: ``tai interactions cancel i_123``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/interactions/{seg(interaction_id)}/cancel")
    emit_result(ctx_obj, data)
