"""``tai connections`` — the person's connections and the deployment's shared ones.

Thin wrappers over the ``/api/connections/*`` routes. The browser sign-in callback
(``/api/connections/oauth/complete``) is not an operator command and is not exposed.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    parse_assignment_arg,
    seg,
)

app = typer.Typer(
    name="connections",
    help="Manage your connections and the deployment's shared ones.",
    no_args_is_help=True,
)

_WAY_HELP = "The way to connect, by its id (omitted: the connector's one way)."
_FIELD_HELP = "A field of the way as KEY=VALUE (repeatable)."
_RETURN_URL_HELP = "Where to return after the sign-in completes (omitted: the deployment's connections page)."
_FOR_ASK_HELP = "A session's connect ask the flow answers, by its id (the id its link carries)."


def _fields(tokens: list[str] | None) -> dict[str, str]:
    return dict(parse_assignment_arg(token, param_hint="--field") for token in tokens or [])


def _way_body(way: str | None, field: list[str] | None, return_url: str | None, for_ask: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {"fields": _fields(field)}
    if way is not None:
        body["way"] = way
    if return_url is not None:
        body["return_url"] = return_url
    if for_ask is not None:
        body["ask"] = for_ask
    return body


@app.command("connectors")
@covers(("GET", "/api/connections/connectors"))
def connectors(ctx: typer.Context) -> None:
    """List the installed services that carry a connector, with their ways and cardinality.

    Example: ``tai connections connectors``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/connections/connectors")
    # The route answers two lists (connectors + categories); this renders the connectors list.
    emit_records(ctx_obj, data, ["id", "item", "display_name", "category", "cardinality"], items_key="connectors")


@app.command("list")
@covers(("GET", "/api/connections"))
def list_connections(ctx: typer.Context) -> None:
    """List your connections and the deployment's shared ones (no secrets).

    Example: ``tai connections list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/connections")
    if not ctx_obj.json_output and isinstance(data, dict):
        data = {**data, "items": [_with_needs(item) for item in data.get("items") or []]}
    emit_records(ctx_obj, data, route=("GET", "/api/connections"))


def _with_needs(item: Any) -> Any:
    """A connection row whose ``scopes_wanted`` reads ``needs: a, b`` (empty when it needs nothing)."""
    if not isinstance(item, dict):
        return item
    wanted = item.get("scopes_wanted") or []
    return {**item, "scopes_wanted": f"needs: {', '.join(wanted)}" if wanted else ""}


@app.command("get")
@covers(("GET", "/api/connections/{connection_id}"))
def get_connection(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Get one connection.

    Example: ``tai connections get <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/connections/{seg(connection_id)}")
    emit_result(ctx_obj, data)


@app.command("connect")
@covers(("POST", "/api/connections/start"))
def connect(
    ctx: typer.Context,
    connector: Annotated[str, typer.Argument(help="Connector id.")],
    way: Annotated[str | None, typer.Option("--way", help=_WAY_HELP)] = None,
    field: Annotated[list[str] | None, typer.Option("--field", help=_FIELD_HELP)] = None,
    return_url: Annotated[str | None, typer.Option("--return-url", help=_RETURN_URL_HELP)] = None,
    for_ask: Annotated[str | None, typer.Option("--for-ask", help=_FOR_ASK_HELP)] = None,
) -> None:
    """Connect an account; prints the authorize URL of a sign-in, or the connection a form made.

    With ``--for-ask`` the connection answers a session's connect ask: a form's connection prints
    ``ask_held`` or ``ask_closed`` where the ask was not answered; a sign-in answers it when it
    completes in the browser.

    Example: ``tai connections connect acme --way token --field api_key=... --for-ask <ask id>``
    """
    ctx_obj = app_context(ctx)
    body = {"connector_id": connector, **_way_body(way, field, return_url, for_ask)}
    with ctx_obj.client() as client:
        data = client.post("/api/connections/start", json=body)
    emit_result(ctx_obj, data)


@app.command("disconnect")
@covers(("DELETE", "/api/connections/{connection_id}"))
def disconnect(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Disconnect (delete) a connection.

    Example: ``tai connections disconnect <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/connections/{seg(connection_id)}")
    emit_result(ctx_obj, data)


@app.command("reconnect")
@covers(("POST", "/api/connections/{connection_id}/reconnect"))
def reconnect(
    ctx: typer.Context,
    connection_id: Annotated[str, typer.Argument(help="Connection id.")],
    way: Annotated[
        str | None, typer.Option("--way", help="Another way to re-make the connection under (omitted: its own).")
    ] = None,
    field: Annotated[list[str] | None, typer.Option("--field", help=_FIELD_HELP)] = None,
    return_url: Annotated[str | None, typer.Option("--return-url", help=_RETURN_URL_HELP)] = None,
    for_ask: Annotated[str | None, typer.Option("--for-ask", help=_FOR_ASK_HELP)] = None,
) -> None:
    """Reconnect a connection: re-run its way, or re-make it under another.

    With ``--for-ask`` the connection answers a session's connect ask, as ``connect`` says.

    Example: ``tai connections reconnect <id> --for-ask <ask id>``
    """
    ctx_obj = app_context(ctx)
    body = _way_body(way, field, return_url, for_ask)
    with ctx_obj.client() as client:
        data = client.post(f"/api/connections/{seg(connection_id)}/reconnect", json=body)
    emit_result(ctx_obj, data)


@app.command("sub-services")
@covers(("PUT", "/api/connections/{connection_id}/sub-services"))
def sub_services(
    ctx: typer.Context,
    connection_id: Annotated[str, typer.Argument(help="Connection id.")],
    sub_service: Annotated[
        list[str], typer.Option("--sub-service", help="The desired enabled sub-service (repeatable).")
    ],
    return_url: Annotated[
        str | None,
        typer.Option("--return-url", help="Where to return if consent is required."),
    ] = None,
) -> None:
    """Change a connection's enabled sub-services.

    Example: ``tai connections sub-services <id> --sub-service mail --sub-service files``
    """
    ctx_obj = app_context(ctx)
    body: dict[str, Any] = {"enabled_sub_services": list(sub_service)}
    if return_url is not None:
        body["return_url"] = return_url
    with ctx_obj.client() as client:
        data = client.put(f"/api/connections/{seg(connection_id)}/sub-services", json=body)
    emit_result(ctx_obj, data)


@app.command("share")
@covers(("POST", "/api/connections/{connection_id}/share"))
def share(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Share your connection with the whole deployment (administrators).

    For a connector of one connection, where the deployment shares another, yours replaces it: that
    one's grant is revoked and it goes back to its owner, revoked. Sharing the shared one again
    changes nothing.

    Example: ``tai connections share <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/connections/{seg(connection_id)}/share", json={"with": "*"})
    emit_result(ctx_obj, data)


@app.command("unshare")
@covers(("POST", "/api/connections/{connection_id}/unshare"))
def unshare(ctx: typer.Context, connection_id: Annotated[str, typer.Argument(help="Connection id.")]) -> None:
    """Make the deployment's shared connection yours alone again.

    Example: ``tai connections unshare <id>``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/connections/{seg(connection_id)}/unshare")
    emit_result(ctx_obj, data)


@app.command("reencrypt-tokens")
@covers(("POST", "/api/connections/tokens/reencrypt"))
def reencrypt_tokens(ctx: typer.Context) -> None:
    """Re-encrypt every stored token and client credential under the current CONNECTORS_KEK.

    Run after rotating CONNECTORS_KEK (old key moved to CONNECTORS_KEK_PREVIOUS) to converge every
    connection blob and every stored OAuth client blob onto the new key so the previous key can be
    retired.

    Example: ``tai connections reencrypt-tokens``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/connections/tokens/reencrypt")
    emit_result(ctx_obj, data)
