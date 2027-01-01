"""The resolver's refusals at a call, in the words of whose connection it is, and what a refused connection keeps.

* On the fixture stack: the two-way item's connection re-made under its ``form`` way records the
  ``oauth`` grant's revocation, and re-made under ``oauth`` again it keeps that record; with no
  vendor app left to refresh its grant, its next use writes it ``error`` with the cause, the record
  keeping ``vendor_revocation``, and the owner's call is refused ``your connection for <name>:
  <cause>``.
* On the discovered-servers profile (access control on): the deployment's shared connection in
  ``error`` refuses another principal's call ``the shared connection for <name>:
  <cause>``; the fake channel item's ``many`` connector refuses a
  call naming another principal's connection ``connection <id> is not yours``, whether its caller
  holds none or one of its own.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import (
    connect_oauth,
    disconnect_all,
    reconnect_oauth,
    set_vendor_app,
    start_connect,
    vendor_app_path,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import signed_in_member, two_service_identities
from tai42_e2e.manifests import CHANNEL_CONNECTOR, PAIR_CONNECTOR, TWO_WAY_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as, refusal_text
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

from ._custom_support import resolver_refusal

_CHANNEL_IN_HAND = "e2e_channel_connection_in_hand"


@pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "probe-tools",
    "helper:idp",
    "topology:replicas",
    "setting:manifest:connectors=e2e_twoway",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)
async def test_an_errored_connection_keeps_its_vendor_revocation_and_refuses_its_owner(
    connections_stack: TaiStack, oauth_idp: OAuthIdp
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    await set_vendor_app(api_a, TWO_WAY_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    connection_id = await connect_oauth(api_a, api_b, TWO_WAY_CONNECTOR, way="signin")
    reconnect = f"/api/connections/{connection_id}/reconnect"
    remade = await api_a.post(reconnect, json={"way": "key", "fields": {"e2e_api_key": "SENTINEL"}})
    assert remade["vendor_revocation"] == "revoked", remade
    assert await reconnect_oauth(api_a, api_b, connection_id, way="signin") == connection_id

    # No vendor app is left to refresh the grant with: its next use writes the record ``error``.
    await api_a.delete(vendor_app_path(TWO_WAY_CONNECTOR))
    async with connections_stack.mcp(port=connections_stack.port_a) as mcp:
        await mcp.call_tool("e2e_age_connection_token", {"connection_id": connection_id})
    refusal = await resolver_refusal(connections_stack, None, TWO_WAY_CONNECTOR)
    view = await api_a.get(f"/api/connections/{connection_id}")
    assert (view["state"], view["vendor_revocation"]) == ("error", "revoked"), view
    assert view["state_text"], view
    assert f"your connection for E2E Two Ways: {view['state_text']}" in refusal, refusal

    await set_vendor_app(api_a, TWO_WAY_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)


_DISCOVERED = pytest.mark.needs(
    "kind:accounts",
    "kind:connectors",
    "kind:identity",
    "mutable",
    "probe-tools",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)


@_DISCOVERED
@pytest.mark.timeout(300)
async def test_the_shared_connection_in_error_is_refused_with_its_cause(
    discovered_connectors_stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    server = oauth_mcp_profile_server
    root = stack.api(port=stack.port_a)
    _sharer_id, sharer = await signed_in_member(stack, root, uniq, role="admin")
    server.set(no_refresh_token=True)
    try:
        connection_id = await connect_oauth(sharer, sharer, PAIR_CONNECTOR)
    finally:
        server.set(no_refresh_token=False)
    await sharer.post(f"/api/connections/{connection_id}/share", json={"with": "*"})
    async with stack.mcp(port=stack.port_a, auth=stack.auth_token) as mcp:
        await mcp.call_tool("e2e_age_connection_token", {"connection_id": connection_id})
    _a_id, a_raw, _b_id, _b_raw = await two_service_identities(stack, uniq)
    refusal = await resolver_refusal(stack, a_raw, PAIR_CONNECTOR)
    view = await sharer.get(f"/api/connections/{connection_id}")
    assert view["state_text"], view
    assert f"the shared connection for E2E Pair: {view['state_text']}" in refusal, refusal

    await sharer.delete(f"/api/connections/{connection_id}")


@_DISCOVERED
async def test_a_call_naming_another_principals_many_connection_is_refused(
    discovered_connectors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    _a_id, a_raw, _b_id, b_raw = await two_service_identities(stack, uniq)
    api_a = ApiClient(stack.base_url(stack.port_a), auth_token=a_raw)
    api_b = ApiClient(stack.base_url(stack.port_a), auth_token=b_raw)
    bobs = await start_connect(api_b, CHANNEL_CONNECTOR, way="account", fields={"account_token": "SENTINEL-b"})
    not_yours = f"connection {bobs['connection_id']} is not yours"

    # Holding none of its own, and holding one: a call naming another's connection is refused the same.
    named = {"connection": bobs["connection_id"]}
    assert not_yours in refusal_text(await call_as(stack, a_raw, _CHANNEL_IN_HAND, named))
    alices = await start_connect(api_a, CHANNEL_CONNECTOR, way="account", fields={"account_token": "SENTINEL-a"})
    assert not_yours in refusal_text(await call_as(stack, a_raw, _CHANNEL_IN_HAND, named))

    await api_a.delete(f"/api/connections/{alices['connection_id']}")
    await api_b.delete(f"/api/connections/{bobs['connection_id']}")
