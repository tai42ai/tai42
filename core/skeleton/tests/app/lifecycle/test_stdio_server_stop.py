"""Leaving the lifespan of the embedded app ends the stdio MCP servers it started."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.process_existence import process_exists
from tai42_kit.process_testing import kill_process
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton import asgi
from tai42_skeleton.app.instance import app

from ..._fakes.access_control_gate import set_access_control

_SERVER = Path(__file__).with_name("_deaf_stdio_mcp_server.py")


@pytest.fixture
def server_pids(tmp_path: Path) -> Iterator[Path]:
    """The directory each started server names its pid in; a server the app left is killed."""
    pids = tmp_path / "pids"
    pids.mkdir()
    yield pids
    for pid in pids.iterdir():
        kill_process(int(pid.name))


@pytest.mark.usefixtures("process_env_restored", "route_registry_restored")
async def test_leaving_the_lifespan_ends_a_pooled_server_that_ignores_its_closed_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server_pids: Path
):
    set_access_control(monkeypatch, enable=False)
    for budget in ("TAI_MCP_MCP_PROBE_TIMEOUT", "MCP_CLIENT_CONNECT_TIMEOUT_SECONDS"):
        monkeypatch.setenv(budget, str(WAIT_TIMEOUT_S))
    reset_all_settings()
    entry = {"title": "deaf", "config": {"command": sys.executable, "args": [str(_SERVER), str(server_pids)]}}
    manifest = tmp_path / "manifest.yml"
    manifest.write_text(json.dumps({"default_routers": "none", "mcp": [entry]}))
    monkeypatch.setattr(app.config.config_manager, "read_env", dict)

    async with asgi.lifespan(asgi.create_app(manifest_path=str(manifest))):
        before = set(server_pids.iterdir())
        assert app.tools.mcp_bound_names("deaf") == {"deaf_ping"}
        async with client_ctx(FastMCPClient, config=entry):
            pass
        (pooled,) = set(server_pids.iterdir()) - before
        assert process_exists(int(pooled.name))

    assert not process_exists(int(pooled.name))
