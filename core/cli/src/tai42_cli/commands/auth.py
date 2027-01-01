"""``tai auth`` — identity and capability introspection, plus member actions.

Thin wrappers over the authed ``/api/auth/me`` route, the PUBLIC
``/api/login/claim`` claim-exchange door (``claim`` runs credential-free, reading the
claim-link fragment key from the public ``/api/login/methods``), and the
admin-only member-actions doors (``tai auth member-actions list`` /
``tai auth member-actions invoke``) that list and invoke the accounts providers'
declared member-admin actions by their opaque keys.
"""

from __future__ import annotations

import sys
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

import typer

from tai42_cli.client import ApiClient
from tai42_cli.commands._account_end import confirm_account_end
from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    load_json_object_arg,
)

app = typer.Typer(
    name="auth",
    help="Identity and capability introspection.",
    no_args_is_help=True,
)


def _link_server(value: str) -> str | None:
    """The server a claim link names, or ``None`` for a bare token or a link of a path or fragment alone.

    A link that names a server without its ``http(s)://`` is refused: its token is good at that
    server only, and nothing says how to reach it.
    """
    if "#" not in value or value.startswith("#"):
        return None
    link = urlsplit(value)
    if link.scheme in ("http", "https") and link.netloc:
        return f"{link.scheme}://{link.netloc}"
    if value.startswith("/") and not link.netloc:
        return None
    raise typer.BadParameter("the pasted link must start with http:// or https:// and its server", param_hint="TOKEN")


def _extract_claim_token(value: str, client: ApiClient) -> str:
    """The claim token from either a bare token or a full claim link.

    A link carries its token in its URL fragment under the key the deployment declares, read
    from the public ``GET /api/login/methods`` (``claim_fragment_key``); the fragment is parsed
    as form-encoded pairs. A bare token (no ``#``) is returned as-is with no request. The token
    is NEVER matched by its mint prefix — the server validates it.
    """
    if "#" not in value:
        return value
    key = client.get("/api/login/methods")["claim_fragment_key"]
    tokens = parse_qs(urlsplit(value).fragment).get(key, [])
    if not tokens:
        raise typer.BadParameter(f"the pasted link carries no {key}= fragment", param_hint="TOKEN")
    if len(tokens) > 1:
        raise typer.BadParameter(
            f"the pasted link carries {len(tokens)} {key}= fragments; exactly one is expected", param_hint="TOKEN"
        )
    return tokens[0]


@app.command("whoami")
@covers(("GET", "/api/auth/me"))
def whoami(ctx: typer.Context) -> None:
    """Print the caller's derived capability projection.

    Example: ``tai auth whoami``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/auth/me")
    emit_result(ctx_obj, data)


@app.command("claim")
@covers(("GET", "/api/login/methods"), ("POST", "/api/login/claim"))
def claim(
    ctx: typer.Context,
    token: Annotated[
        str,
        typer.Argument(
            help="A claim token or a full claim URL/fragment (either works), or '-' to read it from stdin "
            "(keeping it out of shell history)."
        ),
    ],
) -> None:
    """Exchange a one-time claim link for its API key — runs WITHOUT a credential.

    Pass the bare token or the whole claim URL. A URL is exchanged at the server it names,
    whatever server is configured; a bare token, or a link with no server in it, at the
    configured one. The token is taken from the link's fragment, under the key that server
    declares (``GET /api/login/methods``). Pass ``-`` to read the token (or claim URL) from
    stdin, stripped, keeping it off the command line. The exchanged API key is printed ONCE —
    capture it now (there is no second exchange; the link is single-use). A used/unknown/expired
    token answers the same ``unknown or already used claim token``.

    Example: ``tai auth claim 'https://host/login#claim=<token>'``
    """
    ctx_obj = app_context(ctx)
    if token == "-":  # noqa: S105 - "-" is how the caller names stdin, no token
        token = sys.stdin.read()
    token = token.strip()
    # The caller has no key yet — this is the whole point — so both public calls run over the
    # no-credential client path; a stale/wrong credential is never sent to a public door.
    with ctx_obj.client(anonymous=True, server=_link_server(token)) as client:
        claim_token = _extract_claim_token(token, client)
        data = client.post("/api/login/claim", json={"token": claim_token})
    emit_result(ctx_obj, data)


member_actions_app = typer.Typer(
    name="member-actions",
    help="List and invoke the accounts providers' declared member-admin actions.",
    no_args_is_help=True,
)
app.add_typer(member_actions_app, name="member-actions")


@member_actions_app.command("list")
@covers(("GET", "/api/auth/member-actions"))
def list_member_actions(ctx: typer.Context) -> None:
    """List every declared member action by its opaque key, label, provider name, scope, and destructive flag.

    Each registered accounts provider declares its own member-admin actions; the catalog
    carries each by an opaque ``key`` (which `invoke` echoes back), the rendered label, the
    ``provider_name`` the owning provider declares, the placement ``scope``, the
    ``destructive`` confirm hint, and the input/result JSON schemas a caller renders a form
    and a result view from.

    Example: ``tai auth member-actions list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/auth/member-actions")
    emit_records(ctx_obj, data, route=("GET", "/api/auth/member-actions"))


def _ended_account(
    client: ApiClient, action_key: str, target_handle: str | None, ends: str, action_input: dict[str, Any]
) -> tuple[list[str], str]:
    """The principals an action ends, and the name of whom it removes.

    ``ends`` is the action's ``ends_account``: ``member``, every principal of the row
    ``target_handle`` names, else the input field whose value is the one it ends.
    """
    members = client.get("/api/auth/members")["members"]
    row = next((m for m in members if action_key in m["action_keys"] and m["handle"] == target_handle), None)
    if row is None:
        raise typer.BadParameter("names no member this action acts on", param_hint="--target-handle")
    principals = {principal["user_id"]: principal["display_name"] for principal in row["principals"]}
    if ends != "member":
        picked = action_input.get(ends)
        if not isinstance(picked, str) or picked not in principals:
            raise typer.BadParameter(
                f"{ends!r} names one of the member's principals: {', '.join(principals)}", param_hint="--input"
            )
        return [picked], principals[picked]
    return list(principals), ", ".join(dict.fromkeys(principals.values())) or row["id"]


@member_actions_app.command("invoke")
@covers(
    ("GET", "/api/auth/member-actions"),
    ("GET", "/api/auth/members"),
    ("GET", "/api/auth/principals/{user_id}/end"),
    ("POST", "/api/auth/member-actions/invoke"),
)
def invoke_member_action(
    ctx: typer.Context,
    action_key: Annotated[
        str,
        typer.Option(
            "--action-key",
            help="The opaque catalog key of the action to invoke (from `tai auth member-actions list`).",
        ),
    ],
    target_handle: Annotated[
        str | None,
        typer.Option(
            "--target-handle",
            help="The opaque row handle the action acts on (from the members listing); omit for a page-scoped action.",
        ),
    ] = None,
    input_json: Annotated[
        str | None,
        typer.Option("--input", help="The per-action input as a JSON object."),
    ] = None,
    input_file: Annotated[
        str | None,
        typer.Option(
            "--input-file",
            help="Read the per-action input JSON object from a file, or '-' for stdin, keeping a secret off the "
            "command line (a value on argv leaks via ps and shell history).",
        ),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask before an action that ends an account.")] = False,
) -> None:
    r"""Invoke one declared member action by its opaque key.

    The per-action ``input`` is handed to the action's declared input model and validated
    server-side (a declared-field type error is rejected; an unknown key is ignored). The
    result is the provider's opaque result — an invite action, say, returns a one-time
    sign-in link shown only once, so capture it now.

    An action that ends an account (its ``ends_account`` in ``tai auth member-actions list
    --json``) first prints, on stderr, what the account owns and what others use of it, then
    asks, unless ``--yes`` is given; pass ``--yes`` where the input is read from stdin. Where the
    account owns team things or shared connections, the input's ``owned`` says ``keep`` (each passes
    to you) or ``delete``.

    Example: ``tai auth member-actions invoke --action-key <key> \
    --target-handle <handle> --input '{"role": "editor"}'``
    """
    ctx_obj = app_context(ctx)
    input_payload = load_json_object_arg(input_json, input_file, param_hint="--input", file_param_hint="--input-file")
    body = {"action_key": action_key, "target_handle": target_handle, "input": input_payload or {}}
    with ctx_obj.client() as client:
        actions = client.get("/api/auth/member-actions")["actions"]
        ends = next((action["ends_account"] for action in actions if action["key"] == action_key), None)
        if ends is not None:
            principals, name = _ended_account(client, action_key, target_handle, ends, body["input"])
            confirm_account_end(
                client,
                principals,
                name=name,
                owned=body["input"].get("owned"),
                owned_option="'owned' of --input",
                yes=yes,
            )
        data = client.post("/api/auth/member-actions/invoke", json=body)
    emit_result(ctx_obj, data)
