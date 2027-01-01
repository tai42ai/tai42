"""The connection a tool call is handed, and the slots a connector's connections hold.

* The fake connector tool item (``e2e_tool``, a ``one`` connector of one secret field): its call is
  handed the caller's own connection, else the deployment's shared one, recorded on the run's row
  as ``{connection_id, shared}``, and refused with none; the
  caller's second private connection is refused.
* The fake tool item using the fake channel item's ``many`` connector (``e2e_chan``) by
  ``uses_connector``: one connection acts with no argument; with two, a call naming one in
  ``connection`` acts as it and a call naming none is refused naming both; the shared one counts.
* The ``e2e_widgets`` connector's stdio server: the caller's ``form`` connection's
  secret field reaches the server's environment on the request.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import disconnect_all, start_connect
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import CHANNEL_CONNECTOR, TOOL_CONNECTOR, WIDGETS_CONNECTOR
from tai42_e2e.runs_index import listed
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.fingerprint import fingerprint

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "probe-tools",
    "topology:replicas",
    "setting:manifest:connectors=e2e_tool,e2e_chan,e2e_widgets",
    "setting:managed-mcp-server",
)

_IN_HAND = "e2e_connection_in_hand"
_CHANNEL_IN_HAND = "e2e_channel_connection_in_hand"


async def _in_hand(stack: TaiStack, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return answer_of(await call_as(stack, None, tool, arguments))


async def _refused(stack: TaiStack, tool: str, arguments: dict[str, Any] | None = None) -> str:
    return refusal_text(await call_as(stack, None, tool, arguments))


async def _connections_on_runs(api: ApiClient) -> list[dict[str, Any]]:
    """Every entry of the ``connections`` the recent runs' rows record."""
    return [entry for row in await listed(api) for entry in row.get("connections") or []]


async def test_a_tool_is_handed_the_callers_connection_else_the_shared_one(connections_stack: TaiStack) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, TOOL_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    assert "you have no connection for E2E Connector Tools: connect it" in await _refused(stack, _IN_HAND)

    first = await start_connect(api, TOOL_CONNECTOR, way="token", fields={"token": "SENTINEL-first"})
    assert await _in_hand(stack, _IN_HAND) == {
        "id": first["connection_id"],
        "connector_id": TOOL_CONNECTOR,
        "way": "token",
        "shared": False,
        "fields": {"token": fingerprint("SENTINEL-first")},
    }
    # The run's row records the connection the call used.
    assert {"connection_id": first["connection_id"], "shared": False} in await _connections_on_runs(api)
    assert await refusal_of(
        api,
        "POST",
        "/api/connections/start",
        json={"connector_id": TOOL_CONNECTOR, "way": "token", "fields": {"token": "x"}},
    ) == (409, "you already have a connection for E2E Connector Tools: reconnect it")

    # Shared, the first leaves the caller's private slot free.
    await api.post(f"/api/connections/{first['connection_id']}/share", json={"with": "*"})
    second = await start_connect(api, TOOL_CONNECTOR, way="token", fields={"token": "SENTINEL-second"})

    # The caller's own connection first; the shared one only with none.
    assert (await _in_hand(stack, _IN_HAND))["id"] == second["connection_id"]
    await api.delete(f"/api/connections/{second['connection_id']}")
    shared = await _in_hand(stack, _IN_HAND)
    assert (shared["id"], shared["shared"]) == (first["connection_id"], True), shared
    assert {"connection_id": first["connection_id"], "shared": True} in await _connections_on_runs(api)

    await disconnect_all(api, TOOL_CONNECTOR, DEPLOYMENT_PRINCIPAL)


async def test_a_many_connectors_tool_acts_as_the_connection_its_call_names(connections_stack: TaiStack) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, CHANNEL_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    assert "you have no connection for E2E Stub Channel: connect it" in await _refused(stack, _CHANNEL_IN_HAND)

    one = await start_connect(api, CHANNEL_CONNECTOR, way="account", fields={"account_token": "SENTINEL-one"})
    assert (await _in_hand(stack, _CHANNEL_IN_HAND))["id"] == one["connection_id"]

    two = await start_connect(api, CHANNEL_CONNECTOR, way="account", fields={"account_token": "SENTINEL-two"})
    several = "you hold 2 connections for E2E Stub Channel: name one in connection"
    assert several in await _refused(stack, _CHANNEL_IN_HAND)
    named = await _in_hand(stack, _CHANNEL_IN_HAND, {"connection": two["connection_id"]})
    assert (named["id"], named["fields"]) == (
        two["connection_id"],
        {"account_token": fingerprint("SENTINEL-two")},
    )

    # The deployment's shared connection is one of the candidates.
    await api.post(f"/api/connections/{one['connection_id']}/share", json={"with": "*"})
    assert several in await _refused(stack, _CHANNEL_IN_HAND)
    named = await _in_hand(stack, _CHANNEL_IN_HAND, {"connection": one["connection_id"]})
    assert (named["id"], named["shared"]) == (one["connection_id"], True), named

    await disconnect_all(api, CHANNEL_CONNECTOR, DEPLOYMENT_PRINCIPAL)


@pytest.mark.timeout(180)
async def test_a_form_field_reaches_the_stdio_servers_environment(connections_stack: TaiStack) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, WIDGETS_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    record = await start_connect(api, WIDGETS_CONNECTOR, way="key", fields={"e2e_api_key": "SENTINEL-widgets"})
    tool = f"{WIDGETS_CONNECTOR}__reflect_env"

    async def reflected() -> bool:
        async with stack.mcp(port=stack.port_a) as mcp:
            if tool not in await mcp.tool_names():
                return False
        result = await call_as(stack, None, tool, {"key": "e2e_api_key"})
        return not result.is_error and answer_of(result).get("value") == "SENTINEL-widgets"

    await wait_for_async(reflected, deadline=60.0, message=f"{tool} never reflected the connection's field")
    await api.delete(f"/api/connections/{record['connection_id']}")
