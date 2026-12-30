"""A tool on the kit's pooled clients, called through a proxy and directly in turn, on both event loops."""

import asyncio
import inspect
import socketserver
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import uvloop
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from fastmcp.utilities.tests import run_server_async
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.clients.impl.redis import RedisClient, SyncRedisClient
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.net.fetch_url import fetch_url
from tai42_kit.net.testing import url_guard_disabled

from tai42_toolbox.extensions.proxy import proxy

from ._proxy_support import _settings, _Site, _TunnelProxy


@pytest.fixture(params=[asyncio.new_event_loop, uvloop.new_event_loop], ids=["asyncio", "uvloop"])
def runner(request) -> Iterator[asyncio.Runner]:
    with url_guard_disabled(), asyncio.Runner(loop_factory=request.param) as runner:
        yield runner
        runner.run(release_loop_bound_resources())


@pytest.mark.parametrize(
    ("calls", "connections"),
    [
        (["a", "direct"], ["a", "direct"]),
        (["direct", "a"], ["direct", "a"]),
        (["a", "b"], ["a", "b"]),
        (["a", "a"], ["a"]),
    ],
    ids=["proxied-then-plain", "plain-then-proxied", "two-proxies", "one-proxy-twice"],
)
def test_a_fetch_shares_connections_only_with_fetches_of_its_own_way(calls, connections, runner, monkeypatch):
    with _Site() as site, _TunnelProxy("http", site.port) as a, _TunnelProxy("http", site.port) as b:
        proxies = {"a": a, "b": b}
        _settings(monkeypatch, pool=[a.url(), b.url()])

        async def tool() -> int:
            body, _ = await fetch_url(f"http://127.0.0.1:{site.port}/")
            return len(body)

        routed = proxy(tool, "tool", "desc")

        async def run() -> None:
            for way in calls:
                await (tool() if way == "direct" else routed(proxies=[proxies[way].url()]))

        runner.run(run())
        ways = {address: name for name, tunnel in proxies.items() for address in tunnel.exits}
        assert [ways.get(address, "direct") for address in site.connections] == connections
        for name, tunnel in proxies.items():
            assert tunnel.targets == [("127.0.0.1", site.port)] * connections.count(name)


def test_a_mounted_http_servers_tool_is_reached_through_the_proxy_only_where_routed(runner, monkeypatch):
    server = FastMCP("remote")

    @server.tool
    def caller() -> list[str | int]:
        client = get_http_request().client
        assert client is not None
        return [*client]

    async def run() -> None:
        async with run_server_async(server) as url:
            port = int(url.rpartition(":")[2].partition("/")[0])
            config = TaiMCPConfig(title="remote", config=MCPConfig(url=url)).model_dump(mode="json")

            async def tool() -> tuple[str, int]:
                async with FastMCPClient().current(config=config) as client:
                    host, from_port = (await client.call_tool("caller")).data
                    return host, from_port

            with _TunnelProxy("http", port) as tunnel:
                _settings(monkeypatch, pool=[tunnel.url()])
                routed, plain = await proxy(tool, "tool", "desc")(), await tool()
                await release_loop_bound_resources()
            assert set(tunnel.targets) == {("127.0.0.1", port)}
            assert routed in tunnel.exits
            assert plain not in tunnel.exits

    runner.run(run())


class _RedisAnswers(socketserver.StreamRequestHandler):
    """Answers each command ``+PONG`` to a PING and ``+OK`` to anything else."""

    def handle(self) -> None:
        while header := self.rfile.readline():
            words = [self.rfile.read(int(self.rfile.readline()[1:]) + 2)[:-2] for _ in range(int(header[1:]))]
            self.wfile.write(b"+PONG\r\n" if words[0].upper() == b"PING" else b"+OK\r\n")


@contextmanager
def _redis_port() -> Iterator[int]:
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _RedisAnswers) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_address[1]
        server.shutdown()


@pytest.mark.parametrize("client_cls", [RedisClient, SyncRedisClient])
def test_the_platforms_redis_is_reached_from_the_server_itself_in_a_proxied_call(client_cls, runner, monkeypatch):
    with _redis_port() as port, _TunnelProxy("http", port) as tunnel:
        _settings(monkeypatch, pool=[tunnel.url()])

        async def tool() -> bool:
            async with client_ctx(client_cls, url=f"redis://127.0.0.1:{port}/0") as redis:
                pong = await asyncio.to_thread(redis.ping)
                return await pong if inspect.isawaitable(pong) else pong

        assert runner.run(proxy(tool, "tool", "desc")()) is True
        runner.run(release_loop_bound_resources())
        assert tunnel.targets == []
