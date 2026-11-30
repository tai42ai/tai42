"""The connection a tool call is handed, and the slots a connector's connections hold.

* The fake connector tool item (``e2e_tool``, a ``one`` connector of one secret field): its call is
  handed the caller's own connection, else the deployment's shared one, recorded on the run's row
  as ``{connection_id, shared}``, and refused with none; the
  caller's second private connection and the deployment's second shared one are refused.
* The fake tool item using the fake channel item's ``many`` connector (``e2e_chan``) by
  ``uses_connector``: one connection acts with no argument; with two, a call naming one in
  ``connection`` acts as it and a call naming none is refused naming both; the shared one counts.
* The ``e2e_widgets`` item's managed entry over its stdio server: the caller's ``form`` connection's
  secret field reaches the server's environment on the request.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from tai42_e2e.connections import disconnect_all, start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import CHANNEL_CONNECTOR, TOOL_CONNECTOR, WIDGETS_CONNECTOR
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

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


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


async def _call(stack: TaiStack, tool: str, arguments: dict[str, Any] | None = None) -> tuple[bool, Any, str]:
    """Call ``tool``: whether it failed, its data and its text."""
    async with stack.mcp(port=stack.port_a) as mcp:
        result = await mcp.call_tool(tool, arguments or {}, raise_on_error=False)
    text = "".join(getattr(part, "text", "") for part in result.content)
    data = result.data if result.data is not None else result.structured_content
    return result.is_error, data, text


async def _in_hand(stack: TaiStack, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    is_error, data, text = await _call(stack, tool, arguments)
    assert not is_error, text
    return data


async def _refused(stack: TaiStack, tool: str, arguments: dict[str, Any] | None = None) -> str:
    is_error, data, text = await _call(stack, tool, arguments)
    assert is_error, data
    return text


async def _connections_on_runs(api: ApiClient) -> list[dict[str, Any]]:
    """Every entry of the ``connections`` the recent runs' rows record."""
    page = await api.get("/api/runs?pageSize=200")
    return [entry for row in page["items"] for entry in row.get("connections") or []]


async def _status(api: ApiClient, method: str, path: str, body: dict[str, Any]) -> tuple[int, str]:
    response = await api.request_raw(method, path, json=body)
    return response.status_code, response.json().get("error", "")


async def test_a_tool_is_handed_the_callers_connection_else_the_shared_one(connections_stack: TaiStack) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, TOOL_CONNECTOR)
    assert f"no connection for {TOOL_CONNECTOR}" in await _refused(stack, _IN_HAND)

    first = await start_connect(api, TOOL_CONNECTOR, fields={"token": "SENTINEL-first"})
    assert await _in_hand(stack, _IN_HAND) == {
        "id": first["connection_id"],
        "connector_id": TOOL_CONNECTOR,
        "way": "token",
        "shared": False,
        "fields": {"token": _fingerprint("SENTINEL-first")},
    }
    # The run's row records the connection the call used.
    assert {"connection_id": first["connection_id"], "shared": False} in await _connections_on_runs(api)
    assert await _status(
        api, "POST", "/api/connections/start", {"connector_id": TOOL_CONNECTOR, "fields": {"token": "x"}}
    ) == (409, f"you already have a connection for {TOOL_CONNECTOR}; reconnect or disconnect it")

    # Shared, the first leaves the caller's private slot free; the deployment holds one shared connection.
    await api.post(f"/api/connections/{first['connection_id']}/share", json={"with": "*"})
    second = await start_connect(api, TOOL_CONNECTOR, fields={"token": "SENTINEL-second"})
    assert await _status(api, "POST", f"/api/connections/{second['connection_id']}/share", {"with": "*"}) == (
        409,
        f"the deployment already shares a connection for {TOOL_CONNECTOR}",
    )

    # The caller's own connection first; the shared one only with none.
    assert (await _in_hand(stack, _IN_HAND))["id"] == second["connection_id"]
    await api.delete(f"/api/connections/{second['connection_id']}")
    shared = await _in_hand(stack, _IN_HAND)
    assert (shared["id"], shared["shared"]) == (first["connection_id"], True), shared
    assert {"connection_id": first["connection_id"], "shared": True} in await _connections_on_runs(api)

    await disconnect_all(api, TOOL_CONNECTOR)


async def test_a_many_connectors_tool_acts_as_the_connection_its_call_names(connections_stack: TaiStack) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, CHANNEL_CONNECTOR)
    assert f"no connection for {CHANNEL_CONNECTOR}" in await _refused(stack, _CHANNEL_IN_HAND)

    one = await start_connect(api, CHANNEL_CONNECTOR, fields={"account_token": "SENTINEL-one"})
    assert (await _in_hand(stack, _CHANNEL_IN_HAND))["id"] == one["connection_id"]

    two = await start_connect(api, CHANNEL_CONNECTOR, fields={"account_token": "SENTINEL-two"})
    refusal = await _refused(stack, _CHANNEL_IN_HAND)
    assert "name one in connection" in refusal, refusal
    assert one["connection_id"] in refusal, refusal
    assert two["connection_id"] in refusal, refusal
    named = await _in_hand(stack, _CHANNEL_IN_HAND, {"connection": two["connection_id"]})
    assert (named["id"], named["fields"]) == (two["connection_id"], {"account_token": _fingerprint("SENTINEL-two")})

    # The deployment's shared connection is one of the candidates.
    await api.post(f"/api/connections/{one['connection_id']}/share", json={"with": "*"})
    refusal = await _refused(stack, _CHANNEL_IN_HAND)
    assert one["connection_id"] in refusal, refusal
    assert two["connection_id"] in refusal, refusal
    named = await _in_hand(stack, _CHANNEL_IN_HAND, {"connection": one["connection_id"]})
    assert (named["id"], named["shared"]) == (one["connection_id"], True), named

    await disconnect_all(api, CHANNEL_CONNECTOR)


@pytest.mark.timeout(180)
async def test_a_form_field_reaches_the_stdio_servers_environment(connections_stack: TaiStack) -> None:
    stack = connections_stack
    api = stack.api(port=stack.port_a)
    await disconnect_all(api, WIDGETS_CONNECTOR)
    record = await start_connect(api, WIDGETS_CONNECTOR, fields={"e2e_api_key": "SENTINEL-widgets"})
    tool = f"{WIDGETS_CONNECTOR}_default_reflect_env"

    async def reflected() -> bool:
        async with stack.mcp(port=stack.port_a) as mcp:
            if tool not in await mcp.tool_names():
                return False
        is_error, data, _text = await _call(stack, tool, {"key": "e2e_api_key"})
        return not is_error and isinstance(data, dict) and data.get("value") == "SENTINEL-widgets"

    await wait_for_async(reflected, deadline=60.0, message=f"{tool} never reflected the connection's field")
    await api.delete(f"/api/connections/{record['connection_id']}")
