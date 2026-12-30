"""No preset takes the name an MCP server's tool is served under, on any replica.

The managed http MCP server is the ``acme`` entry on a two-replica fleet and is down at
boot. A preset ``acme__ping`` is refused while nothing serves that name and while the
server serves it, at the create and at a rename. The preset ``acme_ping`` (over the probe
tool ``e2e_echo``) is created before the server starts; ``acme`` is then reloaded, and
replica B is restarted so it binds both from a fresh boot. Every replica serves the preset
and the server's tool side by side, each under its own name.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

from tai42_e2e import Infra, wait_for_async
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.managed_mcp import ManagedHttpMcpServer, replicas_mcp_stack
from tai42_e2e.manifests import REPLICAS_MCP_TITLE, replicas_mcp_tool_name
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_result

pytestmark = pytest.mark.needs("process", "helper:managed-mcp-server", "topology:replicas", "mutable")

_SERVED = replicas_mcp_tool_name("ping")
_PRESET = f"{REPLICAS_MCP_TITLE}_ping"
_PRESET_PAYLOAD = "preset-base-ran"
_REFUSAL = (400, f"preset name {_SERVED} must not hold __ or end in _")

# How long a reload on one replica may take to land on the other (the fleet fan-out
# re-probes the server and rebinds).
_REBIND_S = 60.0


@pytest.fixture
def fleet(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[TaiStack, ManagedHttpMcpServer]]:
    server = ManagedHttpMcpServer(tmp_path_factory.mktemp("preset-mcp-name-mcp"))
    try:
        with replicas_mcp_stack(infra, tmp_path_factory.mktemp("preset-mcp-name"), server) as stack:
            yield stack, server
    finally:
        server.stop()


def _preset(name: str) -> dict:
    return {
        "name": name,
        "base_tool": "e2e_echo",
        "description": "echo preset beside an MCP tool",
        "fixed_kwargs": {"payload": _PRESET_PAYLOAD},
    }


async def _assert_served_name_refused(stack: TaiStack) -> None:
    for port in (stack.port_a, stack.port_b):
        assert await refusal_of(stack.api(port=port), "POST", "/api/presets", json=_preset(_SERVED)) == _REFUSAL


async def _run(stack: TaiStack, port: int, name: str) -> str:
    return json.dumps(await run_result(stack.api(port=port), name, {}))


@pytest.mark.timeout(480)
async def test_a_served_mcp_tool_name_is_no_preset_s_on_every_replica(
    fleet: tuple[TaiStack, ManagedHttpMcpServer],
) -> None:
    stack, server = fleet
    api_a = stack.api(port=stack.port_a)

    await _assert_served_name_refused(stack)
    await api_a.post("/api/presets", json=_preset(_PRESET))

    server.start()
    await server.wait_serving()
    report = await api_a.post(f"/api/mcp-status/{REPLICAS_MCP_TITLE}/reload", json={})
    assert report["reachable"] is True, report
    stack.restart("serve-b")

    for port in (stack.port_a, stack.port_b):

        async def both_listed(port: int = port) -> bool:
            return {_SERVED, _PRESET} <= set(await stack.api(port=port).get("/api/tools"))

        await wait_for_async(
            both_listed, deadline=_REBIND_S, message=f"replica on {port} never listed {_SERVED} and {_PRESET}"
        )

    await _assert_served_name_refused(stack)
    for port in (stack.port_a, stack.port_b):
        api = stack.api(port=port)
        renamed = await refusal_of(api, "POST", f"/api/presets/{_PRESET}/rename", json={"new_name": _SERVED})
        assert renamed == _REFUSAL
        presets = {row["name"]: row["conflicted"] for row in await api.get("/api/presets")}
        assert presets[_PRESET] is False, presets
        assert _SERVED not in presets, presets

        served = await _run(stack, port, _SERVED)
        assert "pong" in served, served
        preset = await _run(stack, port, _PRESET)
        assert _PRESET_PAYLOAD in preset, preset
