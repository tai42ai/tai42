"""A connection's act binds its connector's mounted servers on every serve worker, from the kept listing.

The fixture items' connectors are in the manifest the stack boots, and their servers are mounted from
them, so a connect, a disconnect or a sub-services act writes no manifest. Each act that gives a
connection a new credential or a changed set of enabled sub-services lists the servers of the
sub-services it enables, keeps the answer, and fires ``bind_listed_mcps``: every serve worker binds
the servers from the kept listing. The served surface is the caller's read: the REAL managed MCP server
(``tai42_e2e_fixtures.managed_mcp_server``) has its ``ping`` tool served under the server's prefix.

* a no-auth connect: the server's tool is served; a disconnect touches no server, so it stays served.
* the two-sub-service ``e2e_noauth_multi`` item: turning one sub-service off leaves its server's tools
  served (a sub-service turned off touches no server and no listing); turning it back on lists it again.
* an OAuth connect completed against the stub sign-in service and its reconnect: the tool is served.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.connections import connect_oauth, reconnect_oauth, set_vendor_app
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.managed_mcp_server import PING_ANNOTATIONS, PING_TITLE

from ._fleet import build_fleet_connectors_stack, connectors_resource_kwargs, wait_present

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:connectors",
        "probe-tools",
        "mutable",
        "process",
        "topology:multiworker",
        "setting:managed-mcp-server",
        "setting:manifest:connectors-fixtures",
        "setting:TAI_MCP_MCP_RELOAD_PROBE_TIMEOUT=15",
    ),
]


async def _serves(stack: TaiStack, tool: str) -> bool:
    async with stack.mcp() as mcp:
        return tool in {listed.name for listed in await mcp.list_tools()}


def _connections_stack(fresh_stack: Callable[..., TaiStack], oauth_idp: OAuthIdp) -> TaiStack:
    return fresh_stack(build_fleet_connectors_stack, resource_kwargs=connectors_resource_kwargs(oauth_idp.base_url))


async def test_a_noauth_connect_binds_the_server_and_a_disconnect_leaves_it(
    fresh_stack: Callable[..., TaiStack], oauth_idp: OAuthIdp
) -> None:
    stack = _connections_stack(fresh_stack, oauth_idp)
    api = stack.api()
    tool = "e2e_noauth_alpha__ping"

    connected = await api.post("/api/connections/start", json={"connector_id": "e2e_noauth_alpha", "way": "open"})
    await wait_present(lambda: _serves(stack, tool), deadline=30.0, message=f"managed tool {tool} not served")
    # The bound tool is re-served with the display title and hints its server advertises.
    async with stack.mcp() as mcp:
        served = next(listed for listed in await mcp.list_tools() if listed.name == tool)
    assert (served.title, served.annotations) == (PING_TITLE, PING_ANNOTATIONS), served

    await api.delete(f"/api/connections/{connected['connection_id']}")
    assert await _serves(stack, tool), (
        f"a disconnect unbound {tool}: the server is the connector's, not the connection's"
    )


# A liveness bound (a bound on a hang, not a performance limit).
@pytest.mark.timeout(60)
async def test_the_sub_services_act_lists_what_it_enables_and_unbinds_nothing(
    fresh_stack: Callable[..., TaiStack], oauth_idp: OAuthIdp
) -> None:
    stack = _connections_stack(fresh_stack, oauth_idp)
    api = stack.api()
    alpha_tool, beta_tool = "e2e_noauth_multi_alpha__ping", "e2e_noauth_multi_beta__ping"

    connected = await api.post("/api/connections/start", json={"connector_id": "e2e_noauth_multi", "way": "open"})
    connection_id = connected["connection_id"]
    assert sorted(connected["enabled_sub_services"]) == ["alpha", "beta"]
    for tool in (alpha_tool, beta_tool):
        await wait_present(lambda tool=tool: _serves(stack, tool), deadline=30.0, message=f"{tool} not served")

    off = await api.put(f"/api/connections/{connection_id}/sub-services", json={"enabled_sub_services": ["alpha"]})
    assert off["enabled_sub_services"] == ["alpha"]
    assert await _serves(stack, beta_tool), "a sub-service turned off touched its server"

    on = await api.put(
        f"/api/connections/{connection_id}/sub-services", json={"enabled_sub_services": ["alpha", "beta"]}
    )
    assert on["enabled_sub_services"] == ["alpha", "beta"]
    assert await _serves(stack, alpha_tool)
    assert await _serves(stack, beta_tool)


# A liveness bound (a bound on a hang, not a performance limit).
@pytest.mark.timeout(30)
@pytest.mark.needs("helper:idp")
async def test_an_oauth_connect_and_its_reconnect_bind_the_server(
    fresh_stack: Callable[..., TaiStack], oauth_idp: OAuthIdp
) -> None:
    stack = _connections_stack(fresh_stack, oauth_idp)
    api = stack.api()
    tool = "e2e_idp__ping"
    await set_vendor_app(api, "e2e_idp", oauth_idp.base_url)

    connection_id = await connect_oauth(api, api, "e2e_idp")
    await wait_present(lambda: _serves(stack, tool), deadline=30.0, message=f"{tool} never served after the connect")

    await reconnect_oauth(api, api, connection_id)
    assert await _serves(stack, tool), f"managed tool {tool} not served after the reconnect"
