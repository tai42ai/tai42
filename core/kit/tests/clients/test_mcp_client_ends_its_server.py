"""The pooled MCP client ends the stdio server it started, whichever way its use ends: the process is gone when the
call returns."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.errors import ClientConnectError

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.process_existence import process_exists
from tai42_kit.process_testing import kill_process
from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

_SERVER = Path(__file__).with_name("_stdio_mcp_server.py")


@dataclass
class _Server:
    """The one server process a test starts, known by the pid it writes."""

    pid_file: Path

    def config(self, initialize: str, *options: str) -> dict[str, Any]:
        args = [str(_SERVER), str(self.pid_file), initialize, *options]
        return {"title": "probe", "config": {"command": sys.executable, "args": args}}

    async def started(self) -> None:
        await poll_until(self.pid_file.exists)

    @property
    def runs(self) -> bool:
        return process_exists(int(self.pid_file.read_text()))


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    """The test's server, its connect budget the suite's own bound; a server the client left is killed."""
    monkeypatch.setenv("MCP_CLIENT_CONNECT_TIMEOUT_SECONDS", str(WAIT_TIMEOUT_S))
    reset_all_settings()
    started = _Server(tmp_path / "server.pid")
    yield started
    if started.pid_file.exists():
        kill_process(int(started.pid_file.read_text()))
    reset_all_settings()


async def test_a_one_shot_client_ends_its_server_as_it_exits(server: _Server):
    async with client_ctx(FastMCPClient, fresh=True, config=server.config("answer")):
        assert server.runs
    assert not server.runs


@pytest.mark.parametrize("options", [(), ("ignore-term",)], ids=["ends-on-term", "ignores-term"])
async def test_a_pooled_client_ends_its_server_as_it_is_closed(server: _Server, options: tuple[str, ...]):
    config = server.config("answer", *options)
    async with client_ctx(FastMCPClient, config=config):
        pass
    assert server.runs
    await FastMCPClient().close(config=config)
    assert not server.runs


async def test_a_connect_past_its_budget_ends_a_server_that_ignores_sigterm(
    server: _Server, monkeypatch: pytest.MonkeyPatch
):
    connect = asyncio.create_task(FastMCPClient()._create(config=server.config("silent", "ignore-term")))
    await server.started()
    # The budget passes at once, on the loop's clock, once the server is up: no host speed decides which comes first.
    loop = asyncio.get_running_loop()
    host_time = loop.time
    monkeypatch.setattr(loop, "time", lambda: host_time() + WAIT_TIMEOUT_S)
    with pytest.raises(ClientConnectError, match="MCP_CLIENT_CONNECT_TIMEOUT_SECONDS"):
        await connect
    assert not server.runs


async def test_a_connect_the_server_refuses_ends_the_server_and_raises_the_refusal(server: _Server):
    with pytest.raises(ClientConnectError, match="the server refuses this client"):
        await FastMCPClient()._create(config=server.config("refuse"))
    assert not server.runs


async def test_a_cancelled_connect_ends_a_server_that_ignores_sigterm_and_raises_the_cancellation(server: _Server):
    connect = asyncio.create_task(FastMCPClient()._create(config=server.config("silent", "ignore-term")))
    await server.started()
    connect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connect
    assert not server.runs
