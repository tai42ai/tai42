"""``tai marketplace connector vendor-app`` — the app a deployment registered at the vendor of an installed connector.

Thin wrappers over the vendor-app routes of an installed item's connector. The client secret is read from
a file or stdin, sent to the route, and never printed.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import app_context, compact, covers, emit_result, read_file_or_stdin, seg

app = typer.Typer(name="connector", help="Manage the connectors installed items ship.", no_args_is_help=True)
vendor_app = typer.Typer(
    name="vendor-app",
    help="Manage the vendor app an installed item's connector signs in with.",
    no_args_is_help=True,
)
app.add_typer(vendor_app, name="vendor-app")

Item = Annotated[str, typer.Argument(help="The installed item's name.")]
Connector = Annotated[str, typer.Argument(help="The id of the connector the item ships.")]

_SET_HELP = (
    "Register the vendor app an installed item's connector signs in with: its client id and secret.\n\n"
    "Example: ``tai marketplace connector vendor-app set team_tools team_tools --client-id app "
    "--client-secret-file - --issuer https://auth.example.com``"
)
_DISCOVER_HELP = (
    "Show how an installed item's connector signs in: its authorization servers, the redirect URI to register, "
    "whether a vendor app is set.\n\n"
    "Example: ``tai marketplace connector vendor-app discover team_tools team_tools``"
)


def _route(item: str, connector: str) -> str:
    return f"/api/marketplace/items/{seg(item)}/connectors/{seg(connector)}/vendor-app"


@vendor_app.command("get")
@covers(("GET", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"))
def get_vendor_app(ctx: typer.Context, item: Item, connector: Connector) -> None:
    """Show the vendor app registered for an installed item's connector.

    Example: ``tai marketplace connector vendor-app get team_tools team_tools``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(_route(item, connector))
    emit_result(ctx_obj, data)


@vendor_app.command("set", help=_SET_HELP)
@covers(("PUT", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"))
def set_vendor_app(
    ctx: typer.Context,
    item: Item,
    connector: Connector,
    client_id: Annotated[str, typer.Option("--client-id", help="The client id of the app registered at the vendor.")],
    client_secret_file: Annotated[
        str | None,
        typer.Option(
            "--client-secret-file",
            help="Read the client secret from a file, or from stdin when the path is '-' (never an argument: a "
            "value on argv leaks via ps and shell history). Leave out for an app without a secret.",
        ),
    ] = None,
    auth_method: Annotated[
        str | None,
        typer.Option(
            "--auth-method",
            help="client_secret_post, client_secret_basic or none (default: chosen from the sign-in service).",
        ),
    ] = None,
    issuer: Annotated[
        str | None,
        typer.Option(
            "--issuer",
            help="The sign-in service the app belongs to; the secret is sent to no other. Needed the first time "
            "when the connector declares no sign-in service, as for a server installed from its address; "
            "``discover`` lists them.",
        ),
    ] = None,
) -> None:
    """Register the vendor app an installed item's connector signs in with."""
    secret: str | None = None
    if client_secret_file is not None:
        secret = read_file_or_stdin(client_secret_file, param_hint="--client-secret-file").strip()
        if not secret:
            raise typer.BadParameter("the client secret is empty", param_hint="--client-secret-file")
    ctx_obj = app_context(ctx)
    body = compact(
        {
            "client_id": client_id,
            "client_secret": secret,
            "token_endpoint_auth_method": auth_method,
            "issuer": issuer,
        }
    )
    with ctx_obj.client() as client:
        data = client.put(_route(item, connector), json=body)
    emit_result(ctx_obj, data)


@vendor_app.command("remove")
@covers(("DELETE", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"))
def remove_vendor_app(ctx: typer.Context, item: Item, connector: Connector) -> None:
    """Remove the vendor app registered for an installed item's connector.

    Example: ``tai marketplace connector vendor-app remove team_tools team_tools``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(_route(item, connector))
    emit_result(ctx_obj, data)


@vendor_app.command("discover", help=_DISCOVER_HELP)
@covers(("GET", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app/discovery"))
def discover_vendor_app(ctx: typer.Context, item: Item, connector: Connector) -> None:
    """Show how an installed item's connector signs in."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"{_route(item, connector)}/discovery")
    emit_result(ctx_obj, data)


__all__ = ["app"]
