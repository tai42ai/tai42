"""The marketplace's provider door: the look-up of an address, the install from it, the vendor app, the uninstall.

On the discovered-servers profile (access control on), against the OAuth MCP fixture:

* the look-up of the fixture's address answers its listed sign-in service and persists nothing;
* the install from that address, with every field of its body and its preview, creates an
  ``mcp-server`` item listed under its name with its connector; a body naming both or neither of
  ``ref`` and ``address``, and a ref's field beside ``address``, are refused;
* the vendor app's ``PUT``, ``GET`` (``secret_set``, never the secret) and ``DELETE`` on the created
  item's connector and on the profile's ``e2e_declared`` item's declared sign-in alike, and the
  discovery of each — the server's list for the one, the declared issuer for the other; the ``404`` for
  a pair naming no installed connector and the ``400`` for a connector none of whose ways is ``oauth``;
* the uninstall refused while a ``connected`` connection of its connector exists, and going through
  beside one in ``error`` (its refresh refused for good), which stays its owner's record: listed with
  its state, refused by the resolver as not installed, keeping the name taken, and ended by its
  owner's disconnect; and going through beside one ``revoked`` by its owner's end, the owner enabled again
  holding it the same;
* a connection whose connector no installed item ships refused at its reconnect, its share and its
  unshare with ``400 connector <id> is not installed``, a share of the shared one and an unshare of a
  private one answered unchanged.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.connections import connect_oauth, connections_of, connector_directory, vendor_app_path
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import DECLARED_CONNECTOR, KEYED_CONNECTOR
from tai42_e2e.marketplace_installed import installed_refs
from tai42_e2e.principals import create_principal, disable_principal, enable_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "mutable",
    "probe-tools",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)


async def _status(api: ApiClient, method: str, path: str, json_body: Any = None) -> tuple[int, Any]:
    response = await api.request_raw(method, path, json=json_body)
    return response.status_code, response.json()


async def _call_text(
    stack: TaiStack, tool: str, arguments: dict[str, Any], *, auth: str | None = None
) -> tuple[bool, str]:
    async with stack.mcp(port=stack.port_a, auth=auth or stack.auth_token) as mcp:
        result = await mcp.call_tool(tool, arguments, raise_on_error=False)
    return result.is_error, "".join(getattr(part, "text", "") for part in result.content)


def _sharing(connection_id: str, visibility: str) -> dict[str, Any]:
    return {"name": connection_id, "visibility": visibility, "shared_with": "*" if visibility == "shared" else None}


async def _refused_as_not_installed(api: ApiClient, connection_id: str, connector_id: str, acts: list[str]) -> None:
    """Each act on the connection answers ``400 connector <id> is not installed``."""
    bodies: dict[str, Any] = {"reconnect": {}, "share": {"with": "*"}, "unshare": None}
    for act in acts:
        status, refused = await _status(api, "POST", f"/api/connections/{connection_id}/{act}", bodies[act])
        assert (status, refused["error"]) == (400, f"connector {connector_id} is not installed"), (act, refused)


async def test_the_look_up_persists_nothing_and_the_install_creates_the_item(
    discovered_connectors_stack: TaiStack, server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    api = discovered_connectors_stack.api(port=discovered_connectors_stack.port_a)

    looked_up = await api.post("/api/marketplace/discover", json={"address": server.mcp_url})
    assert (looked_up["issuer"], looked_up["authorization_servers"]) == (server.issuer, [server.issuer]), looked_up
    assert looked_up["registration_supported"] is True, looked_up
    assert looked_up["suggested_id"] not in await connector_directory(api)
    assert looked_up["suggested_id"] not in await installed_refs(api)
    assert server.counters().registrations == []

    name = uniq("srv")
    body = {
        "address": server.mcp_url,
        "name": name,
        "display_name": "Fixture Server",
        "description": "The OAuth MCP fixture, installed from its address.",
        "icon_url": "https://example.invalid/icon.png",
        "category": "dev-tools",
        "scopes": ["mcp", "mcp.write"],
    }
    preview = await api.post("/api/marketplace/install/preview", json=body)
    assert preview["ref"] == name, preview
    assert name not in await connector_directory(api)

    for refused_body, error in (
        ({"ref": "acme/tools", **body}, "give exactly one of ref or address"),
        ({"display_name": "Nothing"}, "give exactly one of ref or address"),
        ({**body, "version": "1.0.0"}, "version is not taken with address"),
    ):
        for path in ("/api/marketplace/install", "/api/marketplace/install/preview"):
            status, refused = await _status(api, "POST", path, refused_body)
            assert (status, refused["error"]) == (400, error), (path, refused_body, refused)

    installed = await api.post("/api/marketplace/install", json=body)
    assert installed["ref"] == name, installed
    assert name in await installed_refs(api)
    connector = (await connector_directory(api))[name]
    assert {key: connector[key] for key in ("item", "display_name", "description", "icon_url", "category")} == {
        "item": name,
        "display_name": "Fixture Server",
        "description": "The OAuth MCP fixture, installed from its address.",
        "icon_url": "https://example.invalid/icon.png",
        "category": "dev-tools",
    }, connector
    assert [(way["id"], way["kind"]) for way in connector["ways"]] == [("signin", "oauth")], connector
    assert [sub["id"] for sub in connector["sub_services"]] == ["default"], connector

    # The sign-in requests the scopes the install named.
    connection_id = await connect_oauth(api, api, name)
    assert {"mcp", "mcp.write"} <= set(server.counters().authorizations[-1]["scope"].split())
    await api.delete(f"/api/connections/{connection_id}")
    await api.post("/api/marketplace/uninstall", json={"ref": name})


async def test_the_vendor_app_of_a_discovered_and_a_declared_sign_in(
    discovered_connectors_stack: TaiStack,
    server: OAuthMcpServer,
    oauth_mcp_profile_server: OAuthMcpServer,
    uniq: Callable[[str], str],
) -> None:
    api = discovered_connectors_stack.api(port=discovered_connectors_stack.port_a)
    name = uniq("srv")
    await api.post("/api/marketplace/install", json={"address": server.mcp_url, "name": name})

    for item, connector, issuer, listed in (
        (name, name, server.issuer, [server.issuer]),
        (DECLARED_CONNECTOR, DECLARED_CONNECTOR, None, [oauth_mcp_profile_server.base_url]),
    ):
        path = vendor_app_path(item, connector)
        discovery = await api.get(f"{path}/discovery")
        assert discovery["authorization_servers"] == listed, discovery
        assert discovery["redirect_uri"], discovery
        status, missing = await _status(api, "GET", path)
        assert (status, missing["error"]) == (404, f"connector {connector} of {item} has no vendor app"), missing

        body: dict[str, Any] = {"client_id": f"{connector}-app", "client_secret": "SENTINEL-vendor-secret"}
        if issuer is not None:
            body["issuer"] = issuer
        put = await api.put(path, json=body)
        got = await api.get(path)
        assert put == got, (put, got)
        assert (got["client_id"], got["issuer"], got["secret_set"]) == (f"{connector}-app", listed[0], True), got
        assert "SENTINEL-vendor-secret" not in str(got)
        assert (await api.get(f"{path}/discovery"))["client_set"] is True

        removed = await api.delete(path)
        assert removed == got, removed
        status, missing = await _status(api, "GET", path)
        assert status == 404, missing

    # The declared sign-in has no server to ask: nothing is set and nothing is granted without a vendor app.
    assert (await api.get(f"{vendor_app_path(DECLARED_CONNECTOR, DECLARED_CONNECTOR)}/discovery"))[
        "client_set"
    ] is False

    status, refused = await _status(api, "GET", vendor_app_path("no_such_item", "no_such_connector"))
    assert (status, refused["error"]) == (404, "no installed item no_such_item ships connector no_such_connector")
    status, refused = await _status(api, "GET", vendor_app_path(KEYED_CONNECTOR, KEYED_CONNECTOR))
    assert (status, refused["error"]) == (
        400,
        f"connector {KEYED_CONNECTOR} takes no vendor app: none of its ways is oauth",
    ), refused

    await api.post("/api/marketplace/uninstall", json={"ref": name})


# An install, a first connect and two uninstalls, each a fleet reload: the test carries its own bound.
@pytest.mark.timeout(300)
async def test_the_uninstall_refuses_a_connected_connection_and_leaves_an_errored_one_to_its_owner(
    discovered_connectors_stack: TaiStack, server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    api = stack.api(port=stack.port_a)
    server.set(no_refresh_token=True)
    name = uniq("srv")
    await api.post("/api/marketplace/install", json={"address": server.mcp_url, "name": name})
    connection_id = await connect_oauth(api, api, name)
    shared = await api.post(f"/api/connections/{connection_id}/share", json={"with": "*"})
    assert shared == _sharing(connection_id, "shared"), shared

    status, refused = await _status(api, "POST", "/api/marketplace/uninstall", {"ref": name})
    assert (status, refused["error"]) == (
        409,
        f"connector {name} has 1 connection(s) in use; disconnect them first",
    ), refused

    # The grant cannot be refreshed: its next use writes the connection ``error`` with the cause.
    server.expire_access_tokens()
    is_error, text = await _call_text(stack, f"{name}_default_ping", {})
    assert is_error, text
    assert "reconnect_required" in text, text
    errored = await api.get(f"/api/connections/{connection_id}")
    assert (errored["state"], errored["state_text"]) == ("error", "the grant has no refresh token"), errored

    revocations = len(server.counters().revocations)
    await api.post("/api/marketplace/uninstall", json={"ref": name})
    assert name not in await installed_refs(api)
    # The uninstall purges nothing and calls no vendor.
    assert len(server.counters().revocations) == revocations
    (kept,) = await connections_of(api, name)
    assert (kept["connection_id"], kept["state"]) == (connection_id, "error"), kept
    is_error, text = await _call_text(stack, "e2e_resolve_connection", {"connector_id": name})
    assert is_error, text
    assert f"connector {name} is not installed" in text, text
    status, taken = await _status(api, "POST", "/api/marketplace/install", {"address": server.mcp_url, "name": name})
    assert status == 409, taken
    assert "connection record(s) are still stored under this name" in taken["error"], taken

    # The shared one shared again changes nothing; its unshare and its reconnect are refused.
    again = await api.post(f"/api/connections/{connection_id}/share", json={"with": "*"})
    assert again == _sharing(connection_id, "shared"), again
    await _refused_as_not_installed(api, connection_id, name, ["unshare", "reconnect"])
    assert (await api.get(f"/api/connections/{connection_id}"))["visibility"] == "shared"

    await api.delete(f"/api/connections/{connection_id}")
    assert await connections_of(api, name) == []


# An install, a first connect, the owner's end and enable, and an uninstall: the test carries its own bound.
@pytest.mark.timeout(300)
async def test_the_uninstall_goes_through_beside_a_revoked_connection_its_owner_still_holds(
    discovered_connectors_stack: TaiStack, server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    root = stack.api(port=stack.port_a)
    name = uniq("srv")
    await root.post("/api/marketplace/install", json={"address": server.mcp_url, "name": name})
    owner, _display = await create_principal(root, uniq, kind="service", role="admin")
    token = (await mint_key_for(root, uniq, owner))[1]
    owner_api = root.with_token(token)
    connection_id = await connect_oauth(owner_api, owner_api, name)
    revocations = len(server.counters().revocations)

    # The owner's end revokes the connection at the vendor and writes it ``revoked``; the owner, enabled again,
    # still holds the record.
    await disable_principal(root, owner)
    await enable_principal(root, owner)
    assert len(server.counters().revocations) == revocations + 1

    await root.post("/api/marketplace/uninstall", json={"ref": name})
    assert name not in await installed_refs(root)
    (kept,) = await connections_of(owner_api, name)
    assert (kept["connection_id"], kept["state"]) == (connection_id, "revoked"), kept
    is_error, text = await _call_text(stack, "e2e_resolve_connection", {"connector_id": name}, auth=token)
    assert is_error, text
    assert f"connector {name} is not installed" in text, text

    # The private one unshared changes nothing; its share and its reconnect are refused.
    unshared = await owner_api.post(f"/api/connections/{connection_id}/unshare")
    assert unshared == _sharing(connection_id, "private"), unshared
    await _refused_as_not_installed(owner_api, connection_id, name, ["share", "reconnect"])
    assert (await owner_api.get(f"/api/connections/{connection_id}"))["visibility"] == "private"

    await owner_api.delete(f"/api/connections/{connection_id}")
    assert await connections_of(owner_api, name) == []
