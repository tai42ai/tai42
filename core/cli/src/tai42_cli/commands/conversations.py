"""``tai conversations`` — manage the conversation routing table.

The group its thread, answer-record, person and config commands join. Thin wrappers over the
authed ``/api/conversations*`` management routes. The channel door and the authed message door
are not operator routes and are not exposed here.
"""

from __future__ import annotations

from typing import Annotated

import typer
from tai42_contract.tools import RetryLevel

from tai42_cli.commands import (
    conversations_configs,
    conversations_messages,
    conversations_persons,
    conversations_threads,
)
from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    merge_assignments,
    parse_assignment_arg,
    seg,
)
from tai42_cli.commands._conversion_options import ConvertOption, conversion_lines
from tai42_cli.commands._retry_option import RETRY_HELP
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(
    name="conversations",
    help="Manage conversation routes.",
    no_args_is_help=True,
)


#: How one text of ``--reply`` is given.
_REPLY_FORM = "CODE.LOCALE=TEXT or, for a reply that counts, CODE.LOCALE.FORM=TEXT"


def _reply_texts(given: list[str]) -> dict[str, dict[str, str | dict[str, str]]]:
    """The route's ``reply_texts``, by code then language, of the repeated ``--reply`` values."""
    named: dict[str, str] = {}
    merge_assignments(
        named,
        (parse_assignment_arg(token, param_hint="--reply", form=_REPLY_FORM) for token in given),
        source="--reply",
    )
    texts: dict[str, dict[str, str | dict[str, str]]] = {}
    for name, text in named.items():
        code, *path = name.split(".")
        if len(path) not in (1, 2) or not all((code, *path)):
            raise typer.BadParameter(f"expected {_REPLY_FORM}, got {name!r}", param_hint="--reply")
        locale, *form = path
        languages = texts.setdefault(code, {})
        if not form:
            whole = languages.setdefault(locale, text)
            mixed = isinstance(whole, dict)
        else:
            forms = languages.setdefault(locale, {})
            mixed = isinstance(forms, str)
            if not isinstance(forms, str):
                forms[form[0]] = text
        if mixed:
            raise typer.BadParameter(
                f"{code}.{locale} was given both one text and its plural forms", param_hint="--reply"
            )
    return texts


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


@app.command("reply-codes")
@covers(("GET", "/api/conversation-reply-codes"))
def list_reply_codes(
    ctx: typer.Context,
    door: Annotated[
        str | None,
        typer.Option(
            "--door",
            help="A route's door, as `create --door` takes it: adds the replies only its channel sends.",
        ),
    ] = None,
) -> None:
    """List the replies a route may word with `create --reply`, each with its code and built-in text.

    Example: ``tai conversations reply-codes --door channel:web``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/conversation-reply-codes", params=compact({"door": door}))
    emit_records(
        ctx_obj,
        data if ctx_obj.json_output else [*data["platform"], *data["channel"]],
        ["code", "description", "default", "tokens", "required_tokens", "plural_token"],
    )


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
    retry: Annotated[RetryLevel | None, typer.Option("--retry", help=RETRY_HELP)] = None,
    start_expr: Annotated[
        str | None,
        typer.Option(
            "--start-expr",
            help=(
                "jq mapping the inbound turn payload to the started run's kwargs on a tool target, or to the "
                "session's input {text, attachments, unseen} on an agent or a session target."
            ),
        ),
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
        typer.Option(
            "--reply-expr",
            help=(
                "jq mapping the run's result ($turn/$asks/$parked bound) on a tool target, or each final message "
                "{text, structured?} on an agent or a session target, to the reply."
            ),
        ),
    ] = None,
    convert: ConvertOption = None,
    initial_mode: Annotated[
        str,
        typer.Option("--initial-mode", help="Default control mode when a thread has no override: 'agent' or 'manual'."),
    ] = "agent",
    connection_id: Annotated[
        str | None,
        typer.Option(
            "--connection",
            help="A channel door whose channel names a connector (`tai channels list` shows it): the id of the "
            "connection the route answers from, the route owner's own or a shared one.",
            metavar="ID",
        ),
    ] = None,
    our_identity: Annotated[
        str | None,
        typer.Option(
            "--identity",
            help="A channel door whose channel names no connector: the address on that channel clients message; "
            "`tai channels list` shows each channel's hint.",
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
    answer_retention_ttl_seconds: Annotated[
        int | None,
        typer.Option(
            "--answer-retention-ttl-seconds",
            help="Per-route override (positive) of the seconds a finished answer record is kept; unset uses the "
            "global value.",
        ),
    ] = None,
    sync_wait_max_seconds: Annotated[
        int | None,
        typer.Option(
            "--sync-wait-max-seconds",
            help="Per-route override (positive) of the longest wait for an inline answer; unset uses the global value.",
        ),
    ] = None,
    working_signal_max_seconds: Annotated[
        float | None,
        typer.Option(
            "--working-signal-max-seconds",
            help="Per-route override of the longest stretch the typing indicator is shown; 0 turns it off; unset "
            "uses the global value.",
        ),
    ] = None,
    max_outbound_chunks: Annotated[
        int | None,
        typer.Option(
            "--max-outbound-chunks",
            help="Per-route override (positive) of the most channel messages one answer may be split into; unset "
            "uses the global value.",
        ),
    ] = None,
    pair_code_ttl_seconds: Annotated[
        int | None,
        typer.Option(
            "--pair-code-ttl-seconds",
            help="Per-route override (positive) of the seconds a pairing code stays valid; unset uses the global "
            "value.",
        ),
    ] = None,
    owed_greeting_ttl_seconds: Annotated[
        int | None,
        typer.Option(
            "--owed-greeting-ttl-seconds",
            help="Per-route override (positive) of the seconds a first-contact greeting without a pairing code "
            "waits for the first reply; unset uses the global value.",
        ),
    ] = None,
    reply: Annotated[
        list[str] | None,
        typer.Option(
            "--reply",
            metavar="CODE.LOCALE=TEXT",
            help=(
                "The route's own text for one reply in one language, by the reply's code; `tai conversations "
                "reply-codes` lists the codes. A reply that counts takes one text, or one per plural form as "
                "CODE.LOCALE.FORM=TEXT, the form 'other' among them. Repeatable; none in the conversation's "
                "languages sends the built-in English text."
            ),
        ),
    ] = None,
    locale: Annotated[
        str | None,
        typer.Option(
            "--locale",
            help=(
                "The conversation's language of last resort; without it a participant of unknown language reads the "
                "built-in English replies, even where the route holds its own English text."
            ),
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
    run the target — the ``runs_as`` key's live grants bound the turn. A ``tool`` target may map the
    message to the run's kwargs (``--start-expr``), build the extras mapping handed to the started
    target (``--extras-expr``), cancel or resume its parked interactions
    (``--cancel-expr``/``--resume-expr``) and map the result to the reply (``--reply-expr``); a reply
    of null/blank sends nothing. An ``agent`` or ``session`` target's message is an input of a
    session: ``--start-expr`` may shape that input ``{text, attachments, unseen}`` and
    ``--reply-expr`` map each final message ``{text, structured?}`` to the reply; it takes none of
    ``--retry``, ``--extras-expr``, ``--cancel-expr`` or ``--resume-expr``.

    Example: ``tai conversations create chat-line --door channel:twilio \
    --connection 4f1c2a7e-0b5d-4c3a-9e61-2d8f7b6a5c10 --target-name relay \
    --runs-as svc``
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
    if convert:
        body["conversions"] = conversion_lines(convert)
    body |= compact(
        {"retry": retry, "connection_id": connection_id, "our_identity": our_identity, "callback_url": callback_url}
    )
    if turns_per_hour_override is not None:
        body["turns_per_hour_override"] = turns_per_hour_override
    # Pack only the settings the operator gave, so the route follows the installation's value of every other.
    body |= compact(
        {
            "answer_retention_ttl_seconds": answer_retention_ttl_seconds,
            "sync_wait_max_seconds": sync_wait_max_seconds,
            "working_signal_max_seconds": working_signal_max_seconds,
            "max_outbound_chunks": max_outbound_chunks,
            "pair_code_ttl_seconds": pair_code_ttl_seconds,
            "owed_greeting_ttl_seconds": owed_greeting_ttl_seconds,
        }
    )
    if locale is not None:
        body["locale"] = locale
    # Pack only the overlap keys the operator gave, so the server applies its own policy default
    # to every unspecified knob; omit the object entirely when none is given.
    overlap = compact(
        {"running": overlap_running, "deliver": overlap_deliver, "settle_seconds": overlap_settle_seconds}
    )
    if overlap:
        body["overlap"] = overlap
    if reply:
        body["reply_texts"] = _reply_texts(reply)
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


register_sharing_commands(
    app,
    group="conversations",
    noun_with_article="a conversation route",
    path="/api/conversations/{route_name}",
    argument_help="Route name (slug).",
)

# A nameless sub-app's commands join this group under their own names.
for _concern in (conversations_threads, conversations_messages, conversations_persons, conversations_configs):
    app.add_typer(_concern.app)
