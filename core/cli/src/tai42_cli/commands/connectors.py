"""``tai connectors`` — the connectors in the caller's reach, and the custom ones they make.

Thin wrappers over the ``/api/connectors`` routes. What a custom connector's definition holds is
read from its type's declaration, so no command names a type. A client secret is read from a file
or stdin, sent to the route, and never printed.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Annotated, Any

import typer

from tai42_cli.client import ApiClient
from tai42_cli.commands._common import (
    app_context,
    ask,
    compact,
    covers,
    echo_stderr,
    emit_records,
    emit_result,
    seg,
    unset_options,
)
from tai42_cli.commands._connector_body import (
    changes_credential,
    changes_marked,
    find_type,
    read_client_secret,
    read_credential,
    stored_definition,
    with_set,
    without_fields,
)
from tai42_cli.commands._connector_revokes import print_revoked, warn_connectors_revoked
from tai42_cli.commands._sharing import register_sharing_commands
from tai42_cli.context import AppContext
from tai42_cli.render import one_line, print_json, write_text

app = typer.Typer(
    name="connectors",
    help="Manage the connectors you can connect, and make your own.",
    no_args_is_help=True,
)
vendor_app = typer.Typer(
    name="vendor-app",
    help="Manage the vendor app a marketplace connector signs in with.",
    no_args_is_help=True,
)
app.add_typer(vendor_app, name="vendor-app")

_CONNECTORS = "/api/connectors"

_CONNECTOR_HELP = "The connector's id or name."
_SET_HELP = (
    "A field of the type's definition as FIELD=VALUE (repeatable; tai connectors types lists the fields). A field "
    "of lines takes one line per --set, in order; a field of pairs one pair as FIELD.NAME=VALUE; a field "
    "of connectors one connector's id or name; a code field its text, @PATH for a file's or @- for stdin's."
)
_FIELD_HELP = (
    "A value each person enters to connect (repeatable), as name=NAME,label=TEXT,secret=true|false,"
    "required=true|false,prefix=TEXT. Only name is needed: label defaults to it, secret and required to true."
)
_SLOW_START = (
    "A save that starts a server may take minutes; for a longer wait run tai --timeout 600 connectors <command> ..."
)
_ADD_HELP = (
    "Make a custom connector.\n\n"
    "Say what a person gives to connect with one of --no-credential, --oauth or --field.\n\n"
    f"{_SLOW_START}\n\n"
    "Example: ``tai connectors add notes --type mcp-url --display-name Notes \\\n"
    "--set url=https://mcp.example.com --oauth``"
)
_EDIT_HELP = (
    "Edit a custom connector of yours; what is not named is kept.\n\n"
    "An edit that changes the server or its credential revokes the connections made for it, and asks first.\n\n"
    f"{_SLOW_START}\n\n"
    "Example: ``tai connectors edit notes --set headers.X-Org=acme \\\n"
    "--unset profile``"
)
_VENDOR_SET_HELP = (
    "Register the vendor app a connector signs in with: its client id and secret.\n\n"
    "Example: ``tai connectors vendor-app set team_tools --client-id app \\\n"
    "--client-secret-file - --issuer https://auth.example.com``"
)
_VENDOR_DISCOVER_HELP = (
    "Show how a connector signs in: its authorization servers, the redirect URLs to register, whether a vendor app "
    "is set.\n\n"
    "Example: ``tai connectors vendor-app discover team_tools``"
)

Connector = Annotated[str, typer.Argument(help=_CONNECTOR_HELP)]
SetFields = Annotated[list[str] | None, typer.Option("--set", help=_SET_HELP)]
Description = Annotated[str | None, typer.Option("--description", help="One line on what the connector is for.")]
Category = Annotated[str | None, typer.Option("--category", help="The id of the category it is listed under.")]
NoCredential = Annotated[bool, typer.Option("--no-credential", help="A person gives nothing to connect.")]
OAuth = Annotated[bool, typer.Option("--oauth", help="A person signs in at the server's sign-in service.")]
CredentialFields = Annotated[list[str] | None, typer.Option("--field", help=_FIELD_HELP)]
ClientId = Annotated[
    str | None,
    typer.Option("--client-id", help="With --oauth: the client id of the app you registered at the sign-in service."),
]
ClientSecretFile = Annotated[
    str | None,
    typer.Option(
        "--client-secret-file",
        help="Read the client secret from a file, or from stdin when the path is '-' (never an argument: a value on "
        "argv leaks via ps and shell history). Leave out for an app without a secret.",
    ),
]
AuthMethod = Annotated[
    str | None,
    typer.Option(
        "--auth-method",
        help="client_secret_post, client_secret_basic or none (default: chosen from the sign-in service).",
    ),
]
Profile = Annotated[
    str | None, typer.Option("--profile", help="The sandbox profile a server the platform runs is started under.")
]
RunsAs = Annotated[str | None, typer.Option("--runs-as", help="A key of yours the server runs as, where its type may.")]
SessionTtl = Annotated[
    int | None,
    typer.Option(
        "--session-ttl",
        help="Seconds a connection made with it lasts without being used; the installation's value where none is set.",
    ),
]
Yes = Annotated[bool, typer.Option("--yes", help="Do not ask; needed where stdin carries a value.")]


# --- What a command reads --------------------------------------------------


def _read_directory(client: ApiClient) -> dict[str, Any]:
    return client.get(_CONNECTORS)


def _read_connector(client: ApiClient, connector: str) -> dict[str, Any]:
    return client.get(f"{_CONNECTORS}/{seg(connector)}")


def _read_connector_id(client: ApiClient, connector: str) -> str:
    return _read_connector(client, connector)["id"]


# --- What a command prints -------------------------------------------------


def _print_redirect_urls(directory: Mapping[str, Any]) -> None:
    write_text("\n".join(["Redirect URLs", *map(one_line, directory["redirect_uris"])]))


def _say_starting(display_name: str) -> None:
    echo_stderr(one_line(f"Starting {display_name}…"))


def _emit_saved(
    ctx_obj: AppContext, data: Any, connector: Mapping[str, Any], *, redirects_of: Mapping[str, Any] | None
) -> None:
    """Print the ``connector`` a save answered, the answer ``data`` as it is under ``--json``."""
    if ctx_obj.json_output:
        print_json(data)
        return
    emit_result(ctx_obj, connector)
    if redirects_of is not None:
        _print_redirect_urls(redirects_of)


# --- The commands ----------------------------------------------------------


@app.command("list")
@covers(("GET", "/api/connectors"))
def list_connectors(
    ctx: typer.Context,
    custom: Annotated[bool, typer.Option("--custom", help="Only the connectors people made.")] = False,
    category: Annotated[str | None, typer.Option("--category", help="Only this category's, by its id.")] = None,
) -> None:
    """List the connectors you can connect.

    Example: ``tai connectors list --custom``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = _read_directory(client)
    connectors = [
        each
        for each in data["connectors"]
        if (not custom or each["source"]["kind"] == "custom") and (category is None or each["category"] == category)
    ]
    if not ctx_obj.json_output:
        connectors = [
            {**each, "source": each["source"]["kind"], "ways": ", ".join(way["id"] for way in each["ways"])}
            for each in connectors
        ]
    emit_records(
        ctx_obj,
        {**data, "connectors": connectors},
        ["id", "name", "display_name", "source", "category", "cardinality", "ways", "client_credentials"],
        items_key="connectors",
    )


@app.command("get")
@covers(("GET", "/api/connectors/{connector_id}"), ("GET", "/api/connectors"))
def get_connector(ctx: typer.Context, connector: Connector) -> None:
    """Show a connector, its tools, and the redirect URLs a sign-in client of it registers.

    Example: ``tai connectors get notes``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = _read_connector(client, connector)
        directory = None if ctx_obj.json_output else _read_directory(client)
    emit_result(ctx_obj, data)
    if directory is not None:
        _print_redirect_urls(directory)


def _type_row(connector_type: Mapping[str, Any]) -> dict[str, Any]:
    fields = [
        f"{each['field']} ({each['kind']}{', required' if each['required'] else ''})"
        for each in connector_type["definition"]
    ]
    return {
        **connector_type,
        "fields": ", ".join(fields),
        "credential": ", ".join(connector_type["credential"]["kinds"]),
    }


@app.command("types")
@covers(("GET", "/api/connectors"))
def list_types(ctx: typer.Context) -> None:
    """List the types a custom connector is made of, and the fields each one's definition holds.

    Example: ``tai connectors types``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        types = _read_directory(client)["types"]
    emit_records(
        ctx_obj,
        types if ctx_obj.json_output else [_type_row(each) for each in types],
        ["id", "label", "description", "launch", "fields", "credential", "unavailable_reason"],
    )


@app.command("discover")
@covers(("POST", "/api/connectors/discover"), ("GET", "/api/connectors"))
def discover(ctx: typer.Context, url: Annotated[str, typer.Argument(help="The server's MCP endpoint.")]) -> None:
    """Look up the sign-in a server publishes, and show the redirect URLs a client of it registers.

    Example: ``tai connectors discover https://mcp.example.com``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"{_CONNECTORS}/discover", json={"url": url})
        directory = None if ctx_obj.json_output else _read_directory(client)
    emit_result(ctx_obj, data)
    if directory is not None:
        _print_redirect_urls(directory)


@app.command("add", help=_ADD_HELP)
@covers(("POST", "/api/connectors"), ("GET", "/api/connectors"), ("GET", "/api/connectors/{connector_id}"))
def add_connector(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Its name, which its tools' names start with.")],
    type_id: Annotated[str, typer.Option("--type", help="Its type, as tai connectors types lists them.")],
    display_name: Annotated[str, typer.Option("--display-name", help="The name people read.")],
    set_fields: SetFields = None,
    description: Description = None,
    category: Category = None,
    no_credential: NoCredential = False,
    oauth: OAuth = False,
    client_id: ClientId = None,
    client_secret_file: ClientSecretFile = None,
    auth_method: AuthMethod = None,
    field: CredentialFields = None,
    profile: Profile = None,
    runs_as: RunsAs = None,
    session_ttl: SessionTtl = None,
    principals: Annotated[
        list[str] | None, typer.Option("--with", help="A principal to share it with; repeat for more.")
    ] = None,
) -> None:
    """Make a custom connector."""
    ctx_obj = app_context(ctx)
    credential = read_credential(
        no_credential=no_credential,
        oauth=oauth,
        fields=field,
        client_id=client_id,
        client_secret_file=client_secret_file,
        auth_method=auth_method,
    )
    if credential is None:
        raise typer.BadParameter("pass one of --no-credential, --oauth or --field")
    with ctx_obj.client() as client:
        directory = _read_directory(client)
        connector_type = find_type(directory, type_id)
        body = compact(
            {
                "name": name,
                "display_name": display_name,
                "description": description,
                "category": category,
                "type": type_id,
                "sandbox_profile": profile,
                "runs_as": runs_as,
                "session_ttl_seconds": session_ttl,
                "definition": with_set(
                    connector_type,
                    {},
                    set_fields or [],
                    client_secret_file=client_secret_file,
                    connector_id=partial(_read_connector_id, client),
                ),
                "credential": credential,
                "with": principals or None,
            }
        )
        if connector_type["listing"] == "write":
            _say_starting(display_name)
        data = client.post(_CONNECTORS, json=body)
    _emit_saved(ctx_obj, data, data, redirects_of=directory if oauth else None)


#: The ``--unset`` names that are no definition field: the body's key, and what it is sent as.
_UNSET_OPTIONS: dict[str, tuple[str, Any]] = {
    "profile": ("sandbox_profile", None),
    "runs-as": ("runs_as", None),
    "session-ttl": ("session_ttl_seconds", None),
    "exclude-tools": ("exclude_tools", []),
}


@app.command("edit", help=_EDIT_HELP)
@covers(
    ("PUT", "/api/connectors/{connector_id}"),
    ("GET", "/api/connectors/{connector_id}"),
    ("GET", "/api/connectors"),
    ("GET", "/api/connections"),
)
def edit_connector(
    ctx: typer.Context,
    connector: Connector,
    name: Annotated[str | None, typer.Option("--name", help="Its new name; its tools are renamed with it.")] = None,
    set_fields: SetFields = None,
    unset: Annotated[
        list[str] | None,
        typer.Option(
            "--unset",
            help="Remove a field of the definition, or one pair as FIELD.NAME (repeatable); profile, runs-as, "
            "session-ttl and exclude-tools undo those options.",
        ),
    ] = None,
    display_name: Annotated[str | None, typer.Option("--display-name", help="The name people read.")] = None,
    description: Description = None,
    category: Category = None,
    exclude_tools: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude-tools",
            help="A tool not to offer, by the server's own name (repeatable); the ones named replace the ones before.",
        ),
    ] = None,
    no_credential: NoCredential = False,
    oauth: OAuth = False,
    client_id: ClientId = None,
    client_secret_file: ClientSecretFile = None,
    auth_method: AuthMethod = None,
    field: CredentialFields = None,
    profile: Profile = None,
    runs_as: RunsAs = None,
    session_ttl: SessionTtl = None,
    yes: Yes = False,
) -> None:
    """Edit a custom connector of the caller's."""
    ctx_obj = app_context(ctx)
    credential = read_credential(
        no_credential=no_credential,
        oauth=oauth,
        fields=field,
        client_id=client_id,
        client_secret_file=client_secret_file,
        auth_method=auth_method,
    )
    body = compact(
        {
            "name": name,
            "display_name": display_name,
            "description": description,
            "category": category,
            "sandbox_profile": profile,
            "runs_as": runs_as,
            "session_ttl_seconds": session_ttl,
            "exclude_tools": exclude_tools or None,
            "credential": credential,
        }
    )
    body |= unset_options(body, [each for each in unset or [] if each in _UNSET_OPTIONS], _UNSET_OPTIONS)
    unset_fields = [each for each in unset or [] if each not in _UNSET_OPTIONS]
    with ctx_obj.client() as client:
        stored = _read_connector(client, connector)
        if not stored["source"].get("mine"):
            raise typer.BadParameter(f"{connector} is not a custom connector of yours", param_hint="CONNECTOR")
        directory = _read_directory(client)
        connector_type = find_type(directory, stored["source"]["type"])
        before = stored_definition(connector_type, stored["definition"])
        after = with_set(
            connector_type,
            without_fields(connector_type, before, unset_fields),
            set_fields or [],
            client_secret_file=client_secret_file,
            connector_id=partial(_read_connector_id, client),
        )
        if set_fields or unset_fields:
            body["definition"] = after
        ends = changes_marked(connector_type, "ends_connections", before, after) or changes_credential(
            stored["credential"], credential
        )
        if ends and warn_connectors_revoked(client, [stored]) and not yes:
            ask(f"Save {stored['display_name']}?")
        if connector_type["listing"] == "write" and changes_marked(connector_type, "starts", before, after):
            _say_starting(display_name or stored["display_name"])
        data = client.put(f"{_CONNECTORS}/{seg(stored['id'])}", json=body)
    _emit_saved(ctx_obj, data, data["connector"], redirects_of=directory if oauth else None)
    if not ctx_obj.json_output:
        print_revoked(stored["noun"], data["revoked_connections"], stored["id"])


@app.command("remove")
@covers(
    ("DELETE", "/api/connectors/{connector_id}"),
    ("GET", "/api/connectors/{connector_id}"),
    ("GET", "/api/connections"),
)
def remove_connector(ctx: typer.Context, connector: Connector, yes: Yes = False) -> None:
    """Delete a custom connector of yours and everything it made, its connections among them.

    Example: ``tai connectors remove notes``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        stored = _read_connector(client, connector)
        if stored["source"].get("mine"):
            warn_connectors_revoked(client, [stored])
        if not yes:
            ask(f"Remove {stored['display_name']}?")
        data = client.delete(f"{_CONNECTORS}/{seg(stored['id'])}")
    if ctx_obj.json_output:
        print_json(data)
    else:
        print_revoked(stored["noun"], data["revoked_connections"], stored["id"])


register_sharing_commands(
    app,
    group="connectors",
    noun_with_article="a connector",
    path="/api/connectors/{connector_id}",
    argument_help=_CONNECTOR_HELP,
)


# --- The vendor app --------------------------------------------------------


def _vendor_app_route(connector: str) -> str:
    return f"{_CONNECTORS}/{seg(connector)}/vendor-app"


@vendor_app.command("get")
@covers(("GET", "/api/connectors/{connector_id}/vendor-app"))
def get_vendor_app(ctx: typer.Context, connector: Connector) -> None:
    """Show the vendor app registered for a connector.

    Example: ``tai connectors vendor-app get team_tools``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(_vendor_app_route(connector))
    emit_result(ctx_obj, data)


@vendor_app.command("set", help=_VENDOR_SET_HELP)
@covers(("PUT", "/api/connectors/{connector_id}/vendor-app"))
def set_vendor_app(
    ctx: typer.Context,
    connector: Connector,
    client_id: Annotated[str, typer.Option("--client-id", help="The client id of the app registered at the vendor.")],
    client_secret_file: ClientSecretFile = None,
    auth_method: AuthMethod = None,
    issuer: Annotated[
        str | None,
        typer.Option(
            "--issuer",
            help="The sign-in service the app belongs to; the secret is sent to no other. Needed the first time "
            "when the connector declares no sign-in service; ``discover`` lists them.",
        ),
    ] = None,
) -> None:
    """Register the vendor app a connector signs in with."""
    body = compact(
        {
            "client_id": client_id,
            "client_secret": read_client_secret(client_secret_file),
            "token_endpoint_auth_method": auth_method,
            "issuer": issuer,
        }
    )
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(_vendor_app_route(connector), json=body)
    emit_result(ctx_obj, data)


@vendor_app.command("remove")
@covers(("DELETE", "/api/connectors/{connector_id}/vendor-app"))
def remove_vendor_app(ctx: typer.Context, connector: Connector) -> None:
    """Remove the vendor app registered for a connector.

    Example: ``tai connectors vendor-app remove team_tools``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(_vendor_app_route(connector))
    emit_result(ctx_obj, data)


@vendor_app.command("discover", help=_VENDOR_DISCOVER_HELP)
@covers(("GET", "/api/connectors/{connector_id}/vendor-app/discovery"))
def discover_vendor_app(ctx: typer.Context, connector: Connector) -> None:
    """Show how a connector signs in."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"{_vendor_app_route(connector)}/discovery")
    emit_result(ctx_obj, data)


__all__ = ["app"]
