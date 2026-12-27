"""Leaving the lifespan of the embedded app ends the stdio MCP servers it started."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.mcp import FastMCPClient

from tai42_skeleton import asgi
from tai42_skeleton.app.instance import app

from ..._fakes.access_control_gate import set_access_control
from ._stdio_servers import StdioServers


@pytest.mark.usefixtures("process_env_restored", "route_registry_restored")
async def test_leaving_the_lifespan_ends_a_pooled_server_that_ignores_its_closed_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdio_servers: StdioServers
):
    set_access_control(monkeypatch, enable=False)
    # The boot read builds the app's worker bus; the stopped bus goes with the test.
    monkeypatch.setattr(app, "_bus", None)
    entry = stdio_servers.entry()
    manifest = tmp_path / "manifest.yml"
    manifest.write_text(json.dumps({"default_routers": "none", "mcp": [entry.model_dump(mode="json")]}))
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)

    async with asgi.lifespan(asgi.create_app(manifest_path=str(manifest))):
        listed_by = stdio_servers.pids
        assert app.tools.mcp_bound_names("srv") == {"srv_ping"}
        async with client_ctx(FastMCPClient, config=entry.model_dump()):
            pass
        (pooled,) = stdio_servers.pids - listed_by
        assert pooled in stdio_servers.running

    assert stdio_servers.running == set()
