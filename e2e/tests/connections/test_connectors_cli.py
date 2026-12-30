"""``tai connectors`` run as a maker and as an administrator run it, on the discovered-servers profile.

* ``add``, ``get``, ``list --custom``, ``edit``, ``share``, ``unshare`` and ``remove`` over a connector of one key; an
  edit and a removal say what they revoke and ask.
* ``--session-ttl``: how long a connection made with the connector lives without being used.
* ``types`` and ``discover``; an ``--oauth`` connector's client, its secret read from a file and stored sealed.
* What the command line itself refuses, nothing made.
* ``vendor-app discover``, ``get``, ``set`` and ``remove`` over an installed item's connector.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from tai42_skeleton.connectors.settings import ConnectorEngineConfig

from tai42_e2e.connections import connection_view, connections_of, connector_directory, reconnect, start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import PAIR_CONNECTOR
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.tai_cli import cli_declined, cli_json, cli_refusal, cli_text, run_tai, table_fields, table_rows
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

from ._custom_support import KEY_FIELD, KEY_WAY, HeaderMcpServer, administrator

pytestmark = pytest.mark.needs(
    "kind:connectors", "kind:identity", "kind:accounts", "mutable", "topology:replicas", "cli"
)

_SECRET = "cli-client-secret"
_KEY_FIELD_OPTION = "name=X-Api-Key,label=API key,secret=true,required=true,prefix=Key "


class _Connectors:
    """``tai connectors`` as the stack's administrator key runs it."""

    def __init__(self, stack: TaiStack, cwd: Path) -> None:
        assert stack.auth_token is not None
        self._origin = stack.origin(stack.port_a)
        self._token = stack.auth_token
        self._cwd = cwd

    def __call__(
        self, *args: str, json_flag: bool = False, stdin: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run_tai(self._origin, self._token, self._cwd, "connectors", *args, json_flag=json_flag, stdin=stdin)


@pytest.fixture
def connectors(discovered_connectors_stack: TaiStack, tmp_path: Path) -> _Connectors:
    return _Connectors(discovered_connectors_stack, tmp_path)


def _with_redirects(printed: str) -> tuple[dict[str, str], list[str]]:
    """A printed connector's table by field, and the redirect URLs printed after it."""
    table, urls = printed.split("Redirect URLs\n")
    return table_fields(table), urls.splitlines()


def _with_revoked(printed: str) -> tuple[dict[str, str], str]:
    """An edited connector's table by field, and the line on what the edit revoked."""
    table, _, revoked = printed.rstrip("\n").rpartition("\n")
    return table_fields(table), revoked


def _usage(result: subprocess.CompletedProcess[str]) -> str:
    """What a usage error prints, its box and its line breaks taken off."""
    assert (result.returncode, result.stdout) == (2, ""), result
    return " ".join(result.stderr.replace("│", " ").split())


# -- a connector's life ----------------------------------------------------------------------------


@pytest.mark.timeout(300)
async def test_a_connector_is_added_read_edited_shared_and_removed(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    connectors: _Connectors,
    key_server: HeaderMcpServer,
    uniq: Callable[[str], str],
) -> None:
    name = uniq("cli")
    added = table_fields(
        cli_text(
            connectors(
                "add",
                name,
                "--type",
                "mcp-url",
                "--display-name",
                "Keyed Server",
                "--set",
                f"url={key_server.url}",
                "--set",
                "headers.X-Org=acme",
                "--field",
                _KEY_FIELD_OPTION,
            )
        )
    )
    connector = added["id"]
    assert (added["name"], added["display_name"]) == (name, "Keyed Server"), added
    read = await root.get(f"/api/connectors/{connector}")
    assert read["definition"] == {"url": key_server.url, "headers": {"X-Org": "acme"}}
    (field,) = read["ways"][0]["fields"]
    assert (field["key"], field["name"], field["label"], field["prefix"]) == (
        KEY_FIELD,
        "X-Api-Key",
        "API key",
        "Key ",
    ), field

    printed, redirects = _with_redirects(cli_text(connectors("get", name)))
    assert (printed["id"], printed["name"]) == (connector, name)
    assert redirects == (await root.get("/api/connectors"))["redirect_uris"]
    assert cli_json(connectors("get", connector, json_flag=True)) == read

    rows = table_rows(cli_text(connectors("list", "--custom")))
    assert {row["source"] for row in rows} == {"custom"}
    assert [row for row in rows if row["id"] == connector] == [
        {
            "id": connector,
            "name": name,
            "display_name": "Keyed Server",
            "source": "custom",
            "category": read["category"],
            "cardinality": "one",
            "ways": KEY_WAY,
            "client_credentials": "",
        }
    ]

    person = await administrator(discovered_connectors_stack, uniq)
    shared = cli_json(connectors("share", name, "--with", person.principal, json_flag=True))
    assert (shared["source"]["visibility"], shared["source"]["shared_with"]) == ("shared", [person.principal]), shared
    await start_connect(root, connector, way=KEY_WAY, fields={KEY_FIELD: "mine"})
    await start_connect(person.api, connector, way=KEY_WAY, fields={KEY_FIELD: "theirs"})

    # A new name for people ends nothing, so nothing is asked.
    edited, revoked = _with_revoked(cli_text(connectors("edit", name, "--display-name", "Edited Server")))
    assert (edited["display_name"], revoked) == ("Edited Server", f"Revoked 0 connections of {connector}.")

    move = ("edit", name, "--set", f"url={key_server.url}?moved=1", "--unset", "headers.X-Org")
    printed = cli_declined(connectors(*move, stdin="n\n"))
    assert "This revokes 2 connections (1 of other people)\n" in printed, printed
    assert "Save Edited Server?" in printed, printed
    assert (await root.get(f"/api/connectors/{connector}"))["definition"] == read["definition"]
    moved = cli_json(connectors(*move, "--yes", json_flag=True))
    assert moved["revoked_connections"] == 2, moved
    definition = (await root.get(f"/api/connectors/{connector}"))["definition"]
    assert (definition["url"], definition.get("headers") or {}) == (f"{key_server.url}?moved=1", {})

    await start_connect(person.api, connector, way=KEY_WAY, fields={KEY_FIELD: "theirs"})
    unshared = cli_json(connectors("unshare", name, json_flag=True))
    assert unshared["source"]["visibility"] == "private", unshared
    printed = cli_declined(connectors("remove", name, stdin="n\n"))
    assert "This revokes 1 connection (1 of other people)\n" in printed, printed
    assert "Remove Edited Server?" in printed, printed
    assert connector in await connector_directory(root)
    assert cli_text(connectors("remove", name, "--yes")) == f"Revoked 1 connection of {connector}.\n"
    assert connector not in await connector_directory(root)
    assert cli_refusal(connectors("get", connector), 404) == out_of_reach("connector", connector)
    assert [each["state"] for each in await connections_of(person.api, connector)] == ["revoked", "revoked"]


# -- how long its connections live -----------------------------------------------------------------


def _keyed(name: str, server: HeaderMcpServer) -> tuple[str, ...]:
    """``add`` of a connector ``name`` over ``server``, connected with one key."""
    named = ("add", name, "--type", "mcp-url", "--display-name", "Keyed Server")
    return (*named, "--set", f"url={server.url}", "--field", _KEY_FIELD_OPTION)


def _session_life(stack: TaiStack, connection_id: str) -> timedelta:
    """How long after its credential was written the connection's session ends, where no one uses it."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT session_expires_at - credential_written_at FROM connector_connections WHERE connection_id = %s",
            (connection_id,),
        )
        ((life,),) = cur.fetchall()
    return life


@pytest.mark.timeout(300)
async def test_a_connectors_session_ttl_is_the_life_of_a_connection_no_one_uses(
    root: ApiClient, connectors: _Connectors, key_server: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    added = cli_json(connectors(*_keyed(uniq("brief"), key_server), "--session-ttl", "5", json_flag=True))
    assert added["source"]["session_ttl_seconds"] == 5, added

    made = await start_connect(root, added["id"], way=KEY_WAY, fields={KEY_FIELD: "mine"})

    async def lapsed() -> bool:
        read = await root.request_raw("GET", f"/api/connections/{made['connection_id']}")
        return read.status_code == 404

    await wait_for_async(lapsed, deadline=30.0, message="the connection outlived its connector's session ttl")


@pytest.mark.timeout(300)
async def test_an_edited_session_ttl_ends_no_connection_and_counts_from_its_next_write(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    connectors: _Connectors,
    key_server: HeaderMcpServer,
    uniq: Callable[[str], str],
) -> None:
    name, key = uniq("lasting"), {KEY_FIELD: "mine"}
    added = cli_json(connectors(*_keyed(name, key_server), json_flag=True))
    assert added["source"]["session_ttl_seconds"] is None, added
    made = await start_connect(root, added["id"], way=KEY_WAY, fields=key)
    connection_id = str(made["connection_id"])

    def assert_life(expected: timedelta) -> None:
        # The session's end is taken just after the credential's instant, in the same write.
        life = _session_life(discovered_connectors_stack, connection_id)
        assert expected <= life < expected + timedelta(minutes=1), life

    installation: timedelta = ConnectorEngineConfig.model_fields["max_session_ttl"].default
    standing = installation
    assert_life(standing)
    edits = (
        (["--session-ttl", "7200"], 7200, timedelta(hours=2)),
        (["--unset", "session-ttl"], None, installation),
    )
    for options, seconds, life in edits:
        _edited, revoked = _with_revoked(cli_text(connectors("edit", name, *options)))
        assert revoked == f"Revoked 0 connections of {added['id']}."
        read = cli_json(connectors("get", name, json_flag=True))
        assert read["source"]["session_ttl_seconds"] == seconds, read
        assert (await connection_view(root, connection_id))["state"] == "connected"
        assert_life(standing)

        await reconnect(root, connection_id, key)
        assert_life(life)
        standing = life

    refused = cli_refusal(connectors("edit", name, "--session-ttl", "0"), 400)
    assert "session_ttl_seconds: Input should be greater than 0" in refused
    assert_life(standing)


# -- the types, the look-up and a sign-in's client -------------------------------------------------


async def test_types_and_discover_print_what_a_connector_is_made_of(
    root: ApiClient, connectors: _Connectors, server: OAuthMcpServer
) -> None:
    types = {row["id"]: row for row in table_rows(cli_text(connectors("types")))}
    assert types["mcp-url"] == {
        "id": "mcp-url",
        "label": "MCP server by URL",
        "description": "A server you reach over https. Sign in, a key, or no credential.",
        "launch": "http",
        "fields": "url (url, required), headers (pairs)",
        "credential": "none, oauth, form",
        "unavailable_reason": "",
    }
    directory = await root.get("/api/connectors")
    assert cli_json(connectors("types", json_flag=True)) == directory["types"]

    found = await root.post("/api/connectors/discover", json={"url": server.mcp_url})
    assert cli_json(connectors("discover", server.mcp_url, json_flag=True)) == found
    printed, redirects = _with_redirects(cli_text(connectors("discover", server.mcp_url)))
    assert server.issuer in printed["sign_in"]
    assert redirects == directory["redirect_uris"]


async def test_a_sign_ins_client_is_read_from_a_file_and_stored_sealed(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    connectors: _Connectors,
    server: OAuthMcpServer,
    tmp_path: Path,
    uniq: Callable[[str], str],
) -> None:
    secret_file = tmp_path / "client-secret.txt"
    secret_file.write_text(f"{_SECRET}\n")
    printed = cli_text(
        connectors(
            "add",
            uniq("signed"),
            "--type",
            "mcp-url",
            "--display-name",
            "Signed Server",
            "--set",
            f"url={server.mcp_url}",
            "--oauth",
            "--client-id",
            "cli-app",
            "--client-secret-file",
            str(secret_file),
            "--auth-method",
            "client_secret_basic",
        )
    )
    assert _SECRET not in printed
    added, redirects = _with_redirects(printed)
    assert added["client_credentials"] == "set"
    assert redirects == (await root.get("/api/connectors"))["redirect_uris"]
    read = await root.get(f"/api/connectors/{added['id']}")
    assert read["credential"]["client"] == {"client_id": "cli-app", "token_endpoint_auth_method": "client_secret_basic"}

    with connect_stack_postgres(discovered_connectors_stack.resources) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT client_id, encrypted_blob FROM connector_oauth_clients WHERE connector_id = %s", (added["id"],)
        )
        ((client_id, blob),) = cur.fetchall()
    assert client_id == "cli-app"
    assert blob
    assert _SECRET.encode() not in bytes(blob)


# -- what the command line refuses -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "text"),
    [
        ([], "pass one of --no-credential, --oauth or --field"),
        (["--no-credential", "--oauth"], "pass only one of --no-credential, --oauth and --field"),
        (["--no-credential", "--client-id", "app"], "--client-id is given with --oauth alone"),
        (["--oauth", "--auth-method", "none"], "--client-secret-file and --auth-method need --client-id"),
        (["--field", "label=Key"], "a field needs a name, got 'label=Key'"),
        (["--no-credential", "--set", "command=x"], "command is not a field of type mcp-url: url, headers"),
    ],
    ids=["no-credential-named", "two-credentials", "client-without-oauth", "method-alone", "unnamed-field", "set"],
)
async def test_add_refuses_options_that_do_not_go_together(
    root: ApiClient, connectors: _Connectors, uniq: Callable[[str], str], options: list[str], text: str
) -> None:
    name = uniq("usage")
    refused = connectors("add", name, "--type", "mcp-url", "--display-name", "Refused", *options)
    assert text in _usage(refused), refused.stderr
    assert name not in {view["name"] for view in (await connector_directory(root)).values()}


async def test_edit_refuses_a_connector_that_is_not_the_callers(connectors: _Connectors) -> None:
    refused = connectors("edit", PAIR_CONNECTOR, "--display-name", "Mine")
    assert f"{PAIR_CONNECTOR} is not a custom connector of yours" in _usage(refused), refused.stderr


# -- the vendor app --------------------------------------------------------------------------------


async def test_the_vendor_app_is_discovered_set_read_and_removed(
    root: ApiClient, connectors: _Connectors, oauth_mcp_profile_server: OAuthMcpServer, tmp_path: Path
) -> None:
    issuer = oauth_mcp_profile_server.issuer
    secret_file = tmp_path / "client-secret.txt"
    secret_file.write_text(_SECRET)
    redirects = (await root.get("/api/connectors"))["redirect_uris"]
    none_set = f"connector {PAIR_CONNECTOR} has no vendor app"

    found = cli_json(connectors("vendor-app", "discover", PAIR_CONNECTOR, json_flag=True))
    assert (found["redirect_uris"], found["client_set"]) == (redirects, False), found
    assert issuer in str(found["authorization_servers"])
    assert cli_refusal(connectors("vendor-app", "get", PAIR_CONNECTOR), 404) == none_set

    put = ("vendor-app", "set", PAIR_CONNECTOR, "--client-id", "cli-app", "--client-secret-file", str(secret_file))
    set_app = connectors(*put, "--issuer", issuer, json_flag=True)
    try:
        view = {
            "client_id": "cli-app",
            "token_endpoint_auth_method": "client_secret_post",
            "issuer": issuer,
            "secret_set": True,
        }
        assert cli_json(set_app) == view
        printed = cli_text(connectors("vendor-app", "get", PAIR_CONNECTOR))
        assert table_fields(printed) == {**view, "secret_set": "true"}
        assert _SECRET not in set_app.stdout + set_app.stderr + printed
        found = cli_json(connectors("vendor-app", "discover", PAIR_CONNECTOR, json_flag=True))
        assert found["client_set"] is True, found
    finally:
        removed = connectors("vendor-app", "remove", PAIR_CONNECTOR, json_flag=True)
    assert cli_json(removed) == view
    assert cli_refusal(connectors("vendor-app", "get", PAIR_CONNECTOR), 404) == none_set
