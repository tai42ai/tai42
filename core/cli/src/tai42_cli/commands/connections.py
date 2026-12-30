"""``tai connections`` — the person's connections and the deployment's shared ones.

Thin wrappers over the ``/api/connections/*`` routes. The browser sign-in callback
(``/api/connections/oauth/complete``) is not an operator command and is not exposed.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from tai42_cli.client import ApiClient
from tai42_cli.commands._common import (
    app_context,
    ask,
    covers,
    echo_stderr,
    emit_records,
    emit_result,
    load_kwargs_arg,
    merge_assignments,
    parse_assignment_arg,
    read_file_or_stdin,
    reject_double_stdin,
    seg,
)
from tai42_cli.context import AppContext

app = typer.Typer(
    name="connections",
    help="Manage your connections and the deployment's shared ones.",
    no_args_is_help=True,
)

_WAY_HELP = "The way to connect: the id of one of the connector's ways, as tai connectors get lists them."
_RECONNECT_WAY_HELP = "Another way of the service to re-make the connection under; omitted, the way it was made."
_FIELD_HELP = "A field of the way as KEY=VALUE (repeatable)."
_FIELD_FILE_HELP = (
    "A field of the way as KEY=PATH, its value read from the file, or from stdin when the path is '-', instead of "
    "putting a secret on the command line (repeatable)."
)
_RETURN_URL_HELP = "Where to return after the sign-in completes (omitted: the deployment's connections page)."
_YES_HELP = "Do not ask where the connector's server runs in a sandbox; needed where stdin carries a value."
_SETTINGS_HELP = "The settings as a JSON object, in the shape tai connectors get shows as connection_settings_schema."
_SETTINGS_FILE_HELP = "The settings as a JSON object read from a file, or from stdin when the path is '-'."
_SET_HELP = "One setting as KEY=VALUE, the value read as JSON where it is JSON (repeatable)."
_FOR_ASK_HELP = "Complete a sign-in a session asked for: the question's id, as tai session attach prints it."


def _fields(field: list[str] | None, field_file: list[str] | None) -> dict[str, str]:
    """The way's fields from the ``--field`` values and the ``--field-file`` sources.

    Every source is checked before any is read.
    """
    fields: dict[str, str] = {}
    merge_assignments(
        fields, (parse_assignment_arg(token, param_hint="--field") for token in field or []), source="--field"
    )
    sources = [parse_assignment_arg(token, param_hint="--field-file", form="KEY=PATH") for token in field_file or []]
    merge_assignments(fields, sources, source="--field-file")
    reject_double_stdin(*(source for _, source in sources), param_hint="--field-file")
    fields.update((key, read_file_or_stdin(source, param_hint="--field-file").strip()) for key, source in sources)
    return fields


def _way_body(
    way: str | None,
    field: list[str] | None,
    field_file: list[str] | None,
    return_url: str | None,
    for_ask: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"fields": _fields(field, field_file)}
    if way is not None:
        body["way"] = way
    if return_url is not None:
        body["return_url"] = return_url
    if for_ask is not None:
        body["ask"] = for_ask
    return body


def _told_connector(client: ApiClient, connector: str, *, yes: bool) -> dict[str, Any]:
    """The view of ``connector``, an id or a name.

    What its server's running means for the person who connects, where it says so, is printed on
    stderr first and asked about unless ``yes``.
    """
    view = client.get(f"/api/connectors/{seg(connector)}")
    lines = view.get("lines")
    if lines is not None and lines["connect"] is not None:
        echo_stderr(lines["connect"])
        if not yes:
            ask(f"Connect {view['display_name']}?")
    return view


def _emit_flow(ctx_obj: AppContext, data: Any) -> None:
    """Print a connect flow's answer: the URL to open alone, or the connection's record.

    A connection whose ask is left unanswered exits 1.
    """
    authorize_url = data.get("authorize_url")
    emit_result(ctx_obj, data if authorize_url is None or ctx_obj.json_output else authorize_url)
    if data.get("ask_held") is not None:
        unanswered = f"Connected. Your session's question is still open: {data['ask_held']}."
    elif data.get("ask_confirm") is not None:
        confirm = f"tai connections confirm-ask {data['connection_id']} {data['ask']}"
        unanswered = f"{data['ask_confirm']}\nrun {confirm} to answer yes"
    elif data.get("ask_closed") is not None:
        unanswered = f"Connected. The question this answered is no longer open: {data['ask_closed']}."
    else:
        return
    echo_stderr(unanswered)
    raise typer.Exit(code=1)


@app.command("list")
@covers(("GET", "/api/connections"))
def list_connections(ctx: typer.Context) -> None:
    """List your connections and the shared ones.

    Example: ``tai connections list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/connections")
    if not ctx_obj.json_output and isinstance(data, dict):
        data = {**data, "items": [_with_needs(item) for item in data.get("items") or []]}
    emit_records(
        ctx_obj,
        data,
        [
            "connection_id",
            "connector_id",
            "way",
            "account_identity",
            "state",
            "scopes_wanted",
            "visibility",
            "owner",
            "vendor_revocation",
            "unavailable",
        ],
        items_key="items",
    )


def _with_needs(item: Any) -> Any:
    """A connection row whose ``scopes_wanted`` reads ``needs: a, b`` (empty when it needs nothing)."""
    if not isinstance(item, dict):
        return item
    wanted = item.get("scopes_wanted") or []
    return {**item, "scopes_wanted": f"needs: {', '.join(wanted)}" if wanted else ""}


@app.command("get")
@covers(("GET", "/api/connections/{connection_id}"))
def get_connection(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Show a connection.

    Example: ``tai connections get <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/connections/{seg(connection_id)}")
    emit_result(ctx_obj, data)


@app.command("connect")
@covers(("POST", "/api/connections/start"), ("GET", "/api/connectors/{connector_id}"))
def connect(
    ctx: typer.Context,
    connector: Annotated[str, typer.Argument(help="The connector's id or name.")],
    way: Annotated[str, typer.Option("--way", help=_WAY_HELP)],
    field: Annotated[list[str] | None, typer.Option("--field", help=_FIELD_HELP)] = None,
    field_file: Annotated[list[str] | None, typer.Option("--field-file", help=_FIELD_FILE_HELP)] = None,
    return_url: Annotated[str | None, typer.Option("--return-url", help=_RETURN_URL_HELP)] = None,
    for_ask: Annotated[str | None, typer.Option("--for-ask", help=_FOR_ASK_HELP)] = None,
    yes: Annotated[bool, typer.Option("--yes", help=_YES_HELP)] = False,
) -> None:
    r"""Connect a service: sign in to it, or give its form fields.

    Where the connector's server runs in a sandbox, what that means is printed first, and it asks.

    A way that ends in the browser prints the URL to open, alone; any other prints the connection
    it made. With ``--for-ask`` the first answers the session's question when it completes in the
    browser, the other at once. Where the connection is made and the question stays unanswered, the
    reason goes to stderr and the command exits 1.

    Example: ``tai connections connect acme --way token \
    --field-file api_key=key.txt --for-ask <ask id>``
    """
    ctx_obj = app_context(ctx)
    body = _way_body(way, field, field_file, return_url, for_ask)
    with ctx_obj.client() as client:
        body["connector_id"] = _told_connector(client, connector, yes=yes)["id"]
        data = client.post("/api/connections/start", json=body)
    _emit_flow(ctx_obj, data)


@app.command("disconnect")
@covers(("DELETE", "/api/connections/{connection_id}"))
def disconnect(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Disconnect a connection.

    Example: ``tai connections disconnect <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/connections/{seg(connection_id)}")
    emit_result(ctx_obj, data)


@app.command("reconnect")
@covers(
    ("POST", "/api/connections/{connection_id}/reconnect"),
    ("GET", "/api/connections"),
    ("GET", "/api/connectors/{connector_id}"),
)
def reconnect(
    ctx: typer.Context,
    connection_id: Annotated[str, typer.Argument(help="Connection id.")],
    way: Annotated[str | None, typer.Option("--way", help=_RECONNECT_WAY_HELP)] = None,
    field: Annotated[list[str] | None, typer.Option("--field", help=_FIELD_HELP)] = None,
    field_file: Annotated[list[str] | None, typer.Option("--field-file", help=_FIELD_FILE_HELP)] = None,
    return_url: Annotated[str | None, typer.Option("--return-url", help=_RETURN_URL_HELP)] = None,
    for_ask: Annotated[str | None, typer.Option("--for-ask", help=_FOR_ASK_HELP)] = None,
    yes: Annotated[bool, typer.Option("--yes", help=_YES_HELP)] = False,
) -> None:
    """Reconnect a connection whose sign-in expired or was revoked, or re-make it another way.

    It prints, asks and exits as ``tai connections connect`` does, ``--for-ask`` included.

    Example: ``tai connections reconnect <id> --for-ask <ask id>``
    """
    ctx_obj = app_context(ctx)
    body = _way_body(way, field, field_file, return_url, for_ask)
    with ctx_obj.client() as client:
        # The list, since the read of one connection waits for its servers to answer. An id it does not hold is
        # the reconnect's to refuse.
        for connection in client.get("/api/connections")["items"]:
            if connection["connection_id"] == connection_id:
                _told_connector(client, connection["connector_id"], yes=yes)
        data = client.post(f"/api/connections/{seg(connection_id)}/reconnect", json=body)
    _emit_flow(ctx_obj, data)


@app.command("confirm-ask")
@covers(("POST", "/api/connections/{connection_id}/confirm-ask"))
def confirm_ask(
    ctx: typer.Context,
    connection_id: Annotated[str, typer.Argument(help="Connection id.")],
    ask: Annotated[str, typer.Argument(help="The question's id.")],
) -> None:
    """Say yes to a session's question over a connection already made.

    It prints and exits as ``tai connections connect`` does.

    Example: ``tai connections confirm-ask <id> <ask id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/connections/{seg(connection_id)}/confirm-ask", json={"ask": ask})
    _emit_flow(ctx_obj, data)


@app.command("list-tools")
@covers(("POST", "/api/connections/{connection_id}/list-tools"))
def list_tools(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """List a connection's tools again, as its servers offer them now.

    Example: ``tai connections list-tools <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/connections/{seg(connection_id)}/list-tools")
    emit_result(ctx_obj, data)


@app.command("sub-services")
@covers(("PUT", "/api/connections/{connection_id}/sub-services"))
def sub_services(
    ctx: typer.Context,
    connection_id: Annotated[str, typer.Argument(help="Connection id.")],
    enable: Annotated[
        list[str],
        typer.Option("--enable", help="A sub-service to enable; one not named is disabled (repeatable)."),
    ],
    return_url: Annotated[
        str | None,
        typer.Option("--return-url", help="Where to return if consent is required."),
    ] = None,
) -> None:
    """Choose which of a service's sub-services a connection enables.

    Example: ``tai connections sub-services <id> --enable mail --enable files``
    """
    ctx_obj = app_context(ctx)
    body: dict[str, Any] = {"enabled_sub_services": enable}
    if return_url is not None:
        body["return_url"] = return_url
    with ctx_obj.client() as client:
        data = client.put(f"/api/connections/{seg(connection_id)}/sub-services", json=body)
    emit_result(ctx_obj, data)


@app.command("settings")
@covers(("PUT", "/api/connections/{connection_id}/settings"))
def settings(
    ctx: typer.Context,
    connection_id: Annotated[str, typer.Argument(help="Connection id.")],
    settings_json: Annotated[str | None, typer.Option("--settings", help=_SETTINGS_HELP)] = None,
    settings_file: Annotated[str | None, typer.Option("--settings-file", help=_SETTINGS_FILE_HELP)] = None,
    pairs: Annotated[list[str] | None, typer.Option("--set", help=_SET_HELP)] = None,
) -> None:
    """Set a connection's own settings; one not given uses the installation's value.

    What is given replaces all the connection held; with nothing given it has no setting of its own.

    Example: ``tai connections settings <id> --set max_items=5``
    """
    ctx_obj = app_context(ctx)
    own = load_kwargs_arg(
        settings_json,
        settings_file,
        pairs,
        param_hint="--settings",
        file_param_hint="--settings-file",
        kw_param_hint="--set",
    )
    with ctx_obj.client() as client:
        data = client.put(f"/api/connections/{seg(connection_id)}/settings", json={"settings": own})
    emit_result(ctx_obj, data)


@app.command("unshare")
@covers(("POST", "/api/connections/{connection_id}/unshare"))
def unshare(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Stop sharing a connection.

    The deployment's shared connection is its owner's alone again.

    Example: ``tai connections unshare <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/connections/{seg(connection_id)}/unshare")
    emit_result(ctx_obj, data)


@app.command("reencrypt-tokens")
@covers(("POST", "/api/connections/tokens/reencrypt"))
def reencrypt_tokens(ctx: typer.Context) -> None:
    """Re-encrypt every stored token under the current key.

    Run after rotating CONNECTORS_KEK (old key moved to CONNECTORS_KEK_PREVIOUS) to converge every
    connection blob, every stored OAuth client blob and every secret variable onto the new key so the
    previous key can be retired.

    Example: ``tai connections reencrypt-tokens``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/connections/tokens/reencrypt")
    emit_result(ctx_obj, data)
