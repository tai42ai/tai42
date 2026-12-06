"""``tai conversations`` — manage the conversation routing table.

Thin wrappers over the authed ``/api/conversations*`` management routes. The channel
door and the authed message door are not operator routes and are not exposed here.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(
    name="conversations",
    help="Manage conversation routes.",
    no_args_is_help=True,
)


@app.command("list")
@covers(("GET", "/api/conversations"))
def list_routes(ctx: typer.Context) -> None:
    """List conversation routes (each row's callback_secret is withheld).

    Example: ``tai conversations list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/conversations")
    emit_records(ctx_obj, data, route=("GET", "/api/conversations"))


@app.command("get")
@covers(("GET", "/api/conversations/{route_name}"))
def get_route(ctx: typer.Context, route_name: Annotated[str, typer.Argument(help="Route name (slug).")]) -> None:
    """Show one conversation route by name (its callback_secret is withheld).

    Example: ``tai conversations get chat-line``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}")
    emit_result(ctx_obj, data)


@app.command("create")
@covers(("POST", "/api/conversations/{route_name}"))
def create_route(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name — a slug [a-z0-9-]+ (the thread-key handle).")],
    door: Annotated[
        str,
        typer.Option(
            "--door",
            help="Inbound door, by its registry name: 'api:conversations-messages' or a channel's "
            "'channel:<name>' (see `tai channels list`).",
        ),
    ],
    target_name: Annotated[str, typer.Option("--target-name", help="The agent, tool or session (must exist).")],
    runs_as: Annotated[
        str | None,
        typer.Option(
            "--runs-as",
            help=(
                "The api key the turn runs AS, a key of the route's owner: your own key identity or a key you "
                "own, never an account; tokenless-evaluable. Required with access control on, refused with it off."
            ),
            metavar="KEY",
        ),
    ] = None,
    target_kind: Annotated[str, typer.Option("--target-kind", help="Target: 'agent', 'tool' or 'session'.")] = "agent",
    start_expr: Annotated[
        str | None,
        typer.Option("--start-expr", help="jq mapping the inbound turn payload to the started run's kwargs."),
    ] = None,
    cancel_expr: Annotated[
        str | None,
        typer.Option("--cancel-expr", help="jq naming the run's parked interactions to cancel ($parked bound)."),
    ] = None,
    resume_expr: Annotated[
        str | None,
        typer.Option("--resume-expr", help="jq naming the run's parked interactions to resume/take ($parked bound)."),
    ] = None,
    extras_expr: Annotated[
        str | None,
        typer.Option("--extras-expr", help="jq building the extras mapping handed to the started target."),
    ] = None,
    reply_expr: Annotated[
        str | None,
        typer.Option("--reply-expr", help="jq mapping the run's result to the reply ($turn/$asks/$parked bound)."),
    ] = None,
    initial_mode: Annotated[
        str,
        typer.Option("--initial-mode", help="Default control mode when a thread has no override: 'agent' or 'manual'."),
    ] = "agent",
    our_identity: Annotated[
        str | None,
        typer.Option(
            "--identity",
            help="A channel door: the address on that channel clients message; `tai channels list` shows each "
            "channel's hint.",
        ),
    ] = None,
    callback_url: Annotated[
        str | None,
        typer.Option(
            "--callback-url",
            help="The api door: optional https answer-delivery URL; without one the caller polls the message.",
        ),
    ] = None,
    turns_per_hour_override: Annotated[
        int | None,
        typer.Option(
            "--turns-per-hour-override",
            help="Per-route override (positive) of the global per-address turns/hour cap; unset uses the global rate.",
        ),
    ] = None,
    reply_error: Annotated[
        str | None,
        typer.Option(
            "--reply-error",
            help=(
                "Reply sent when a turn the participant sent fails and the target gave no reply of its own. "
                "Unset sends the built-in English text."
            ),
        ),
    ] = None,
    reply_unavailable: Annotated[
        str | None,
        typer.Option(
            "--reply-unavailable",
            help=(
                "Reply sent when a message is refused for the state of its session, its route or its route's key, "
                "or when a session took it and later dropped it. Unset sends the built-in English text."
            ),
        ),
    ] = None,
    reply_slow_down: Annotated[
        str | None,
        typer.Option(
            "--reply-slow-down",
            help="Reply sent when an address is over the turn cap. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_pairing_linked: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-linked",
            help=(
                "Reply sent when a pair code was redeemed and the two persons merged. "
                "Unset sends the built-in English text."
            ),
        ),
    ] = None,
    reply_pairing_unlinked: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-unlinked",
            help="Reply sent when /unlink detached the address. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_pairing_not_linked: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-not-linked",
            help=(
                "Reply sent when /unlink came from an address linked to nothing. Unset sends the built-in English text."
            ),
        ),
    ] = None,
    reply_pairing_code_invalid: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-code-invalid",
            help="Reply sent when a pair-code redeem was refused. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_pairing_code: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-code",
            help=(
                "The /link reply template; must contain {pairing_code} and may contain {expires_at}. "
                "Unset sends the built-in English text."
            ),
        ),
    ] = None,
    reply_pairing_link_unavailable: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-link-unavailable",
            help=(
                "Reply sent when a pair-code redeem met a person being deleted. Unset sends the built-in English text."
            ),
        ),
    ] = None,
    reply_pairing_unlink_unavailable: Annotated[
        str | None,
        typer.Option(
            "--reply-pairing-unlink-unavailable",
            help="Reply sent when /unlink met a person being deleted. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_rejected_unsupported_type: Annotated[
        str | None,
        typer.Option(
            "--reply-rejected-unsupported-type",
            help="Notice for an inbound message the channel cannot bridge. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_rejected_too_large: Annotated[
        str | None,
        typer.Option(
            "--reply-rejected-too-large",
            help="Notice for an inbound file over the size cap. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_rejected_could_not_receive: Annotated[
        str | None,
        typer.Option(
            "--reply-rejected-could-not-receive",
            help="Notice for an inbound file the channel could not fetch. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_rejected_unreadable: Annotated[
        str | None,
        typer.Option(
            "--reply-rejected-unreadable",
            help="Notice for an inbound message the channel could not read. Unset sends the built-in English text.",
        ),
    ] = None,
    reply_rejected_choice_unavailable: Annotated[
        str | None,
        typer.Option(
            "--reply-rejected-choice-unavailable",
            help="Notice for a tap on a choice the channel can no longer read. Unset sends the built-in English text.",
        ),
    ] = None,
    locale: Annotated[
        str | None,
        typer.Option(
            "--locale",
            help="Default BCP 47 locale for templated reply parts when a turn states none; unset means no default.",
        ),
    ] = None,
    overlap_running: Annotated[
        str | None,
        typer.Option(
            "--overlap-running",
            help=(
                "When a newer participant message arrives while a turn is running on the same thread: "
                "'continue' leaves it running (one turn per message), 'cancel' cancels it cooperatively in "
                "favour of the newer message; unset uses the server default ('continue')."
            ),
        ),
    ] = None,
    overlap_deliver: Annotated[
        str | None,
        typer.Option(
            "--overlap-deliver",
            help=(
                "What a turn carries: 'one' exactly one message per turn, 'all' every message accepted since "
                "the last turn started, in order, as one turn; unset uses the server default ('one')."
            ),
        ),
    ] = None,
    overlap_settle_seconds: Annotated[
        int | None,
        typer.Option(
            "--overlap-settle-seconds",
            help=(
                "Seconds a turn waits after its lead message is accepted before it starts, so a burst inside "
                "the window rides one turn (0..30); a value above 0 requires --overlap-deliver all or "
                "--overlap-running cancel. Unset uses the server default (0, no window)."
            ),
        ),
    ] = None,
) -> None:
    r"""Create or replace a conversation route.

    An UPSERT — a name that already exists is REPLACED, rebinding its ``runs_as``
    along with everything else (``created`` is ``false`` for a replace). An api-door
    route's ``callback_secret`` is minted server-side and shown ONCE in the result; it
    signs the delivery callback and is never re-readable. There is no check that you can
    run the target — the ``runs_as`` key's live grants bound the turn. Either target kind may map the
    message to the run's kwargs (``--start-expr``), build the extras mapping handed to the started
    target (``--extras-expr``), cancel or resume its parked interactions
    (``--cancel-expr``/``--resume-expr``) and map the result to the reply (``--reply-expr``); a reply
    of null/blank sends nothing.

    Example: ``tai conversations create chat-line --door channel:twilio --target-name relay \\
    --runs-as svc --identity +15550001111``
    """
    ctx_obj = app_context(ctx)
    body: dict = {
        "door": door,
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": runs_as,
        "initial_mode": initial_mode,
    }
    for name, value in (
        ("start_expr", start_expr),
        ("cancel_expr", cancel_expr),
        ("resume_expr", resume_expr),
        ("extras_expr", extras_expr),
        ("reply_expr", reply_expr),
    ):
        if value is not None:
            body[name] = {"content": value}
    if our_identity is not None:
        body["our_identity"] = our_identity
    if callback_url is not None:
        body["callback_url"] = callback_url
    if turns_per_hour_override is not None:
        body["turns_per_hour_override"] = turns_per_hour_override
    if locale is not None:
        body["locale"] = locale
    # Pack only the overlap keys the operator gave, so the server applies its own policy default
    # to every unspecified knob; omit the object entirely when none is given.
    overlap = compact(
        {"running": overlap_running, "deliver": overlap_deliver, "settle_seconds": overlap_settle_seconds}
    )
    if overlap:
        body["overlap"] = overlap
    # Pack only the reply texts the operator gave, so every unset line keeps its built-in text;
    # omit the catalogue entirely when none is given. The server validates each text.
    reply_texts = compact(
        {
            "error": reply_error,
            "unavailable": reply_unavailable,
            "slow_down": reply_slow_down,
            "pairing_linked": reply_pairing_linked,
            "pairing_unlinked": reply_pairing_unlinked,
            "pairing_not_linked": reply_pairing_not_linked,
            "pairing_code_invalid": reply_pairing_code_invalid,
            "pairing_code": reply_pairing_code,
            "pairing_link_unavailable": reply_pairing_link_unavailable,
            "pairing_unlink_unavailable": reply_pairing_unlink_unavailable,
            "rejected_unsupported_type": reply_rejected_unsupported_type,
            "rejected_too_large": reply_rejected_too_large,
            "rejected_could_not_receive": reply_rejected_could_not_receive,
            "rejected_unreadable": reply_rejected_unreadable,
            "rejected_choice_unavailable": reply_rejected_choice_unavailable,
        }
    )
    if reply_texts:
        body["reply_texts"] = reply_texts
    with ctx_obj.client() as client:
        data = client.post(f"/api/conversations/{seg(route_name)}", json=body)
    emit_result(ctx_obj, data)


@app.command("delete")
@covers(("DELETE", "/api/conversations/{route_name}"))
def delete_route(ctx: typer.Context, route_name: Annotated[str, typer.Argument(help="Route name (slug).")]) -> None:
    """Delete a conversation route by name.

    Example: ``tai conversations delete chat-line``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/conversations/{seg(route_name)}")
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

    On a route whose agent target opens a session per address, the thread is that session: deleting
    it closes the session first, as ``tai session close`` does — only the session's owner may, the
    close refused while a turn runs or waits or work is open unless ``--force``. A person thread's
    session on every route it spans is checked before any is closed, and nothing is closed or
    forgotten where a close is refused. Forgetting clears the thread's answer records and its
    thread indexes. It is absolute: a valid id on its own route always succeeds, reporting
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


@app.command("delete-person")
@covers(("DELETE", "/api/conversations/persons/{person_id}"))
def delete_person(
    ctx: typer.Context,
    person_id: Annotated[str, typer.Argument(help="Person id (uuid4).")],
) -> None:
    """Erase a linked person ENTIRELY — its aggregated thread, its person row and every address index.

    The aggregated ``bridge:@person:<id>`` thread carries the agent checkpoint, answer records,
    thread indexes and mode override across every route it spans; the person row and every
    address→person index mapping are dropped too. Every person it absorbed by a link is cleared
    with it: that person's aggregated thread, and every thread on any route that only this person
    and the persons it absorbed wrote in. A thread another person also wrote in is left to them.
    The answer's ``absorbed_person_ids`` lists the absorbed ids it cleared, so their run traces
    can be deleted. On a route whose agent target opens a session per address, each such thread's
    session is closed first, as ``tai session close`` does: only the session's owner may (404
    otherwise), and a session whose turn runs or waits or whose work is open is refused (409, naming
    the session: stop its turn or close it with ``tai session close --force``, then retry).
    Idempotent: erasing an already-gone person is not an error (``erased: false``), and its
    aggregated checkpoint is forgotten regardless. An id a link absorbed into another person is
    refused (409, naming that person in ``absorbed_into_person_id``: erase that one). A turn in
    flight on a thread the erase clears is refused (409, retry once it drains), and so is a write
    by the person that lands in a thread the erase had not reached, in its last moment (409: the
    erase stays marked, and a retry finishes it and clears that thread too). The same write grant
    that forgets a thread erases a person.

    Example: ``tai conversations delete-person 4f1c0e2a-...``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/conversations/persons/{seg(person_id)}")
    emit_result(ctx_obj, data)


@app.command("get-person")
@covers(("GET", "/api/conversations/persons/{person_id}"))
def get_person(
    ctx: typer.Context,
    person_id: Annotated[str, typer.Argument(help="Person id (uuid4).")],
) -> None:
    """Read a person — its identity, folded addresses and stored ``locale``.

    ``locale`` is the BCP 47 tag the rendering layer resolves text against, or ``null`` when
    none is known.

    Example: ``tai conversations get-person 4f1c0e2a-...``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/persons/{seg(person_id)}")
    emit_result(ctx_obj, data)


@app.command("set-person-locale")
@covers(("PUT", "/api/conversations/persons/{person_id}/locale"))
def set_person_locale(
    ctx: typer.Context,
    person_id: Annotated[str, typer.Argument(help="Person id (uuid4).")],
    locale: Annotated[
        str | None,
        typer.Argument(help="BCP 47 tag (e.g. he-IL); omit to CLEAR the stored locale."),
    ] = None,
) -> None:
    """Set (or clear) a person's stored ``locale``.

    ``locale`` is the operator override the rendering layer resolves text against, winning over
    the channel-seeded value on every later turn. Omit ``locale`` to clear it back to
    no-locale-known. The same write grant that forgets a thread sets a person's locale.

    Example: ``tai conversations set-person-locale 4f1c0e2a-... he-IL``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/conversations/persons/{seg(person_id)}/locale", json={"locale": locale})
    emit_result(ctx_obj, data)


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
    record, and an empty person thread with no ``--address`` is a 400. A target that keeps
    thread memory gets the message appended to that memory as an assistant reply; a target
    with no thread memory skips it.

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


@app.command("get-message")
@covers(("GET", "/api/conversations/{route_name}/messages/{message_id}"))
def get_message(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    message_id: Annotated[str, typer.Argument(help="Answer record message id (uuid4).")],
) -> None:
    """Read one conversation answer record.

    Any holder of the conversations read grant reads any record on the route, whichever door it
    arrived through; a non-admin caller gets the caller-safe projection, with the internal error
    detail withheld.

    Example: ``tai conversations get-message chat-line 4f1c...``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/messages/{seg(message_id)}")
    emit_result(ctx_obj, data)


@app.command("threads")
@covers(("GET", "/api/conversations/{route_name}/threads"))
def list_threads(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    cursor: Annotated[str | None, typer.Option("--cursor", help="The next_cursor of a prior page.")] = None,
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
    """List a route's conversation threads, newest activity first (admin only).

    ``--status`` and ``--address`` filter the listing with a bounded server-side scan; a page
    that spent its scan budget reports ``truncated: true`` (matches may lie beyond it). An
    unknown ``--status`` is refused (400).

    Example: ``tai conversations threads chat-line --status failed``
    """
    ctx_obj = app_context(ctx)
    params: dict = {"pageSize": page_size}
    if cursor is not None:
        params["cursor"] = cursor
    if status is not None:
        params["status"] = status
    if address is not None:
        params["address"] = address
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/threads", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/{route_name}/threads"))


@app.command("search")
@covers(("GET", "/api/conversations/{route_name}/messages/search"))
def search_messages(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    q: Annotated[str, typer.Option("--q", help="The text to search the route's records for.")],
    cursor: Annotated[str | None, typer.Option("--cursor", help="The next_cursor of a prior page.")] = None,
    page_size: Annotated[int, typer.Option("--page-size", help="Records per page (capped server-side).")] = 50,
) -> None:
    """Search a route's answer records by text, across all its threads (admin only).

    Matches an inbound message or an answer containing ``q``. A bounded server-side scan, so a
    page that spent its budget reports ``truncated: true`` (matches may lie beyond it).

    Example: ``tai conversations search chat-line --q widget``
    """
    ctx_obj = app_context(ctx)
    params: dict = {"q": q, "pageSize": page_size}
    if cursor is not None:
        params["cursor"] = cursor
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/messages/search", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/{route_name}/messages/search"))


@app.command("transcript")
@covers(("GET", "/api/conversations/{route_name}/transcript"))
def get_transcript(
    ctx: typer.Context,
    route_name: Annotated[str, typer.Argument(help="Route name (slug).")],
    thread_id: Annotated[str, typer.Argument(help="Thread id (e.g. bridge:chat-line:+15550001111).")],
    cursor: Annotated[str | None, typer.Option("--cursor", help="The next_cursor of a prior page.")] = None,
    page_size: Annotated[int, typer.Option("--page-size", help="Records per page (capped server-side).")] = 50,
    order: Annotated[str, typer.Option("--order", help="Record order: 'asc' (oldest first) or 'desc'.")] = "asc",
    q: Annotated[
        str | None,
        typer.Option("--q", help="Keep only records whose inbound text or answer contains this substring."),
    ] = None,
) -> None:
    """Read one thread's transcript.

    Any holder of the conversations read grant reads any thread's transcript on the route; an
    unknown thread or route is a plain 404.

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
    params: dict = {"thread_id": thread_id, "pageSize": page_size, "order": order}
    if cursor is not None:
        params["cursor"] = cursor
    if q is not None:
        params["q"] = q
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/{seg(route_name)}/transcript", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/{route_name}/transcript"))


@app.command("failed")
@covers(("GET", "/api/conversations/messages/failed"))
def list_failed(ctx: typer.Context) -> None:
    """List answer records whose delivery ended failed (admin only).

    Example: ``tai conversations failed``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/conversations/messages/failed")
    emit_records(ctx_obj, data, route=("GET", "/api/conversations/messages/failed"))


@app.command("config-list")
@covers(("GET", "/api/conversation-configs"))
def list_configs(ctx: typer.Context) -> None:
    """List the per-target conversation configs (multichannel opt-in + first-contact greeting).

    Example: ``tai conversations config-list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/conversation-configs")
    emit_records(ctx_obj, data, route=("GET", "/api/conversation-configs"))


@app.command("config-get")
@covers(("GET", "/api/conversation-configs/{target_kind}/{target_name}"))
def get_config(
    ctx: typer.Context,
    target_kind: Annotated[str, typer.Argument(help="Target kind: 'agent', 'tool' or 'session'.")],
    target_name: Annotated[str, typer.Argument(help="The agent, tool or session name.")],
) -> None:
    """Show one per-target conversation config by (target_kind, target_name).

    Example: ``tai conversations config-get agent assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversation-configs/{seg(target_kind)}/{seg(target_name)}")
    emit_result(ctx_obj, data)


@app.command("config-set")
@covers(("PUT", "/api/conversation-configs/{target_kind}/{target_name}"))
def set_config(
    ctx: typer.Context,
    target_kind: Annotated[str, typer.Argument(help="Target kind: 'agent', 'tool' or 'session' (must exist).")],
    target_name: Annotated[str, typer.Argument(help="The agent, tool or session name (must exist).")],
    multichannel: Annotated[
        bool, typer.Option("--multichannel/--no-multichannel", help="Opt the target into person linking.")
    ] = False,
    greeting_template: Annotated[
        str | None,
        typer.Option(
            "--greeting-template",
            help="First-contact greeting; may reference the {pairing_code} placeholder. Omit for no greeting.",
        ),
    ] = None,
) -> None:
    r"""Create or replace a per-target conversation config.

    An UPSERT — a config for that (target_kind, target_name) is REPLACED if it exists
    (``created`` is ``false`` for a replace). The target must EXIST. ``--greeting-template``
    may reference at most the ``{pairing_code}`` placeholder; omit it (or pass an empty
    value is refused) for no greeting.

    Example: ``tai conversations config-set agent assistant --multichannel \\
    --greeting-template 'Hi! Pair another channel with {pairing_code}'``
    """
    ctx_obj = app_context(ctx)
    body: dict = {"multichannel": multichannel}
    if greeting_template is not None:
        body["greeting_template"] = greeting_template
    with ctx_obj.client() as client:
        data = client.put(f"/api/conversation-configs/{seg(target_kind)}/{seg(target_name)}", json=body)
    emit_result(ctx_obj, data)


@app.command("config-delete")
@covers(("DELETE", "/api/conversation-configs/{target_kind}/{target_name}"))
def delete_config(
    ctx: typer.Context,
    target_kind: Annotated[str, typer.Argument(help="Target kind: 'agent', 'tool' or 'session'.")],
    target_name: Annotated[str, typer.Argument(help="The agent, tool or session name.")],
) -> None:
    """Delete a per-target conversation config by (target_kind, target_name).

    Example: ``tai conversations config-delete agent assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/conversation-configs/{seg(target_kind)}/{seg(target_name)}")
    emit_result(ctx_obj, data)


register_sharing_commands(
    app,
    group="conversations",
    noun_with_article="a conversation route",
    path="/api/conversations/{route_name}",
    argument_help="Route name (slug).",
)
