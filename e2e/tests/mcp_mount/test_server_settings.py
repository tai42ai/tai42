"""An MCP server's own call timeout and schema depth, end to end on a two-replica fleet.

The settings write records the values of one server, and every replica applies them: a call the server
answers later than its own timeout fails, a tool nested deeper than its own depth is not bound, and an
unset value leaves the installation's in force. The server is a manifest entry, then a connector's
mounted server.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e import Infra, wait_for_async
from tai42_e2e.connections import disconnect_all, start_connect
from tai42_e2e.managed_mcp import ManagedHttpMcpServer, replicas_mcp_stack
from tai42_e2e.manifests import REPLICAS_MCP_TITLE, WIDGETS_CONNECTOR
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, result_text

# How long a write on one replica may take to be bound on the other.
_REBIND_S = 60.0

_UNSET = {"call_timeout_seconds": None, "probe_timeout_seconds": None, "schema_max_depth": None}


@pytest.fixture
def replicas_mcp(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    server = ManagedHttpMcpServer(tmp_path_factory.mktemp("server-settings-mcp"))
    server.start()
    try:
        asyncio.run(server.wait_serving())
        with replicas_mcp_stack(infra, tmp_path_factory.mktemp("server-settings"), server) as booted:
            yield booted
    finally:
        server.stop()


async def _set(stack: TaiStack, title: str, own: dict[str, Any]) -> None:
    await stack.api(port=stack.port_a).put(f"/api/mcp-config/entries/{title}/settings", json=own)


async def _wait_settled(stack: TaiStack, title: str, own: dict[str, Any], *, pause_bound: bool) -> None:
    """Wait until both replicas read ``own`` as the server's settings, bind ``ping``, and bind ``pause`` or not."""
    expected = ({**_UNSET, **own}, True, pause_bound)
    for port in (stack.port_a, stack.port_b):

        async def settled(port: int = port) -> bool:
            read = await stack.api(port=port).get(f"/api/mcp-status/{title}/advertised-tools")
            bound = {row["name"]: row["bound"] for row in read["tools"]}
            held = {field: read[field] for field in _UNSET}
            return (held, bound.get(f"{title}__ping"), bound.get(f"{title}__pause")) == expected

        await wait_for_async(settled, deadline=_REBIND_S, message=f"{title} on {port} never settled to {expected}")


async def _pause(stack: TaiStack, title: str, port: int, seconds: float) -> Any:
    return await call_as(stack, None, f"{title}__pause", {"steps": [seconds]}, port=port)


async def _assert_own_values_apply(stack: TaiStack, title: str) -> None:
    """Drive the server ``title`` through its own timeout, its own depth and none."""
    ports = (stack.port_a, stack.port_b)
    await _wait_settled(stack, title, {}, pause_bound=True)

    await _set(stack, title, {"call_timeout_seconds": 1})
    await _wait_settled(stack, title, {"call_timeout_seconds": 1}, pause_bound=True)
    for port in ports:
        assert "mcp_dispatch_failed" in result_text(await _pause(stack, title, port, 30))

    # A write is whole: the depth given alone unsets the timeout.
    await _set(stack, title, {"schema_max_depth": 1})
    await _wait_settled(stack, title, {"schema_max_depth": 1}, pause_bound=False)

    await _set(stack, title, {})
    await _wait_settled(stack, title, {}, pause_bound=True)
    for port in ports:
        assert answer_of(await _pause(stack, title, port, 2)) == {"paused": 2}


@pytest.mark.needs("process", "helper:managed-mcp-server", "topology:replicas", "mutable")
@pytest.mark.timeout(420)
async def test_an_entrys_own_timeout_and_depth_apply_on_every_replica(replicas_mcp: TaiStack) -> None:
    await _assert_own_values_apply(replicas_mcp, REPLICAS_MCP_TITLE)


@pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "topology:replicas",
    "setting:manifest:connectors=e2e_widgets",
    "setting:managed-mcp-server",
)
@pytest.mark.timeout(420)
async def test_a_connectors_servers_own_timeout_and_depth_apply_on_every_replica(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    await disconnect_all(api, WIDGETS_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    await start_connect(api, WIDGETS_CONNECTOR, way="key", fields={"e2e_api_key": "SENTINEL-settings"})
    try:
        await _assert_own_values_apply(connections_stack, WIDGETS_CONNECTOR)
    finally:
        await _set(connections_stack, WIDGETS_CONNECTOR, {})
        await disconnect_all(api, WIDGETS_CONNECTOR, DEPLOYMENT_PRINCIPAL)
