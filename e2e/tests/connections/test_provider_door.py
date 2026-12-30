"""The vendor app of an installed connector, on a two-replica stack with access control on.

Set, read and removed on a connector whose sign-in is discovered at its server and on one whose sign-in is
declared, its secret never answered; what each connector's discovery lists; the sign-in service a discovered
sign-in's vendor app must name; and the refusals of an editor, of a connector that does not exist and of one
no person signs in to.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.connections import vendor_app_path
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.keys import create_service_owner, mint_key_for
from tai42_e2e.manifests import DECLARED_CONNECTOR, DOCUMENT_ORIGIN, KEYED_CONNECTOR, PAIR_CONNECTOR
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "mutable",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)

_SECRET = "SENTINEL-vendor-secret"


@pytest.mark.parametrize(("connector", "automatic_client"), [(PAIR_CONNECTOR, "dynamic"), (DECLARED_CONNECTOR, "none")])
async def test_the_vendor_app_of_a_discovered_and_a_declared_sign_in(
    discovered_connectors_stack: TaiStack,
    oauth_mcp_profile_server: OAuthMcpServer,
    connector: str,
    automatic_client: str,
) -> None:
    stack = discovered_connectors_stack
    api = stack.api(port=stack.port_a)
    # The fixture server is its own sign-in service; a discovered sign-in's vendor app names the one it is for.
    issuer = oauth_mcp_profile_server.issuer
    named = {"issuer": issuer} if connector == PAIR_CONNECTOR else {}
    path = vendor_app_path(connector)
    origins = (stack.origin(stack.port_a), stack.origin(stack.port_b), DOCUMENT_ORIGIN)

    discovery = await api.get(f"{path}/discovery")
    assert sorted(discovery.pop("redirect_uris")) == sorted(f"{origin}/oauth-bridge.html" for origin in origins)
    unset = {"authorization_servers": [issuer], "client_set": False, "automatic_client": automatic_client}
    assert discovery == unset, discovery
    no_vendor_app = (404, f"connector {connector} has no vendor app")
    assert await refusal_of(api, "GET", path) == no_vendor_app

    put = await api.put(path, json={"client_id": f"{connector}-app", "client_secret": _SECRET, **named})
    got = await api.get(path)
    assert put == got, (put, got)
    assert (got["client_id"], got["issuer"], got["secret_set"]) == (f"{connector}-app", issuer, True), got
    assert _SECRET not in str(got)
    assert (await api.get(f"{path}/discovery"))["client_set"] is True

    assert await api.delete(path) == got
    assert await refusal_of(api, "GET", path) == no_vendor_app
    assert await refusal_of(api, "DELETE", path) == no_vendor_app
    assert (await api.get(f"{path}/discovery"))["client_set"] is False


async def test_a_vendor_app_the_connector_cannot_take_is_refused(
    discovered_connectors_stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    api = discovered_connectors_stack.api(port=discovered_connectors_stack.port_a)
    body: dict[str, Any] = {"client_id": "fixture-app", "client_secret": _SECRET}

    # The server of a discovered sign-in lists its sign-in services: the vendor app is for the one it names.
    issuer = oauth_mcp_profile_server.issuer
    response = await api.request_raw("PUT", vendor_app_path(PAIR_CONNECTOR), json=body)
    refused = response.json()
    assert (response.status_code, refused["code"], refused["issuers"]) == (
        400,
        "connector-client-issuer-required",
        [issuer],
    ), refused
    elsewhere = "https://elsewhere.example"
    for connector in (PAIR_CONNECTOR, DECLARED_CONNECTOR):
        assert await refusal_of(api, "PUT", vendor_app_path(connector), json={**body, "issuer": elsewhere}) == (
            400,
            f"the server does not list the sign-in service {elsewhere!r}; it lists: {issuer}",
        )

    assert await refusal_of(api, "GET", vendor_app_path("no_such_connector")) == (
        404,
        out_of_reach("connector", "no_such_connector"),
    )
    assert await refusal_of(api, "GET", vendor_app_path(KEYED_CONNECTOR)) == (
        400,
        f"connector {KEYED_CONNECTOR} has no oauth way",
    )

    editor = await create_service_owner(api, uniq)
    _key_id, raw = await mint_key_for(api, uniq, editor, scopes=["*"])
    status, _refused = await refusal_of(api.with_token(raw), "PUT", vendor_app_path(DECLARED_CONNECTOR), json=body)
    assert status == 403
    assert (await refusal_of(api, "GET", vendor_app_path(DECLARED_CONNECTOR)))[0] == 404
