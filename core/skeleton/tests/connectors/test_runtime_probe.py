"""MCP liveness probe over a faked pooled FastMCP client."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tai42_contract.connectors.providers import McpServerDescriptor, SubServiceDescriptor
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

import tai42_skeleton.connectors.runtime.probe as probe_mod
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.managed_listing import mounted_server
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime.probe import is_probed, probe
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.connectors.token_injection import ManagedAuth

from ..app.lifecycle._stdio_servers import end_every_bounded_connect, stdio_servers_in
from .conftest import CID, installed, make_form_http_descriptor, make_form_stdio_descriptor, make_oauth_descriptor


class _FakeMcpClient:
    def __init__(self, *, tools=None, error: Exception | None = None) -> None:
        self._tools = tools or []
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def list_tools(self):
        if self._error is not None:
            raise self._error
        return self._tools


@pytest.fixture
def install_client(monkeypatch):
    captured = {}

    def _install(*, tools=None, error=None):
        client = _FakeMcpClient(tools=tools, error=error)

        @asynccontextmanager
        async def fake_client_ctx(client_cls, **kwargs):
            captured["kwargs"] = kwargs
            yield client

        monkeypatch.setattr(probe_mod, "client_ctx", fake_client_ctx)
        return captured

    return _install


# -- probe -------------------------------------------------------------------


async def test_probe_unknown_sub_service_is_false(install_client):
    desc = make_oauth_descriptor()
    assert await probe(desc, "nonexistent") is False


def test_a_sandbox_server_alone_is_not_probed():
    http = make_oauth_descriptor()
    sandbox = SubServiceDescriptor(
        id="mail", display_name="Mail", mcp_server=McpServerDescriptor(type="sandbox", command="acme-mcp")
    )
    assert is_probed(http, "mail")
    assert is_probed(make_form_stdio_descriptor(), "search")
    assert is_probed(http, "nonexistent")
    assert not is_probed(http.model_copy(update={"sub_services": {"mail": sandbox}}), "mail")


async def test_probe_live_returns_true(install_client):
    install_client(tools=[SimpleNamespace(name="t", description="d")])
    desc = make_oauth_descriptor()
    assert await probe(desc, "mail", auth=ManagedAuth(connection_id=CID, access_token="at")) is True


async def test_probe_unreachable_returns_false(install_client):
    install_client(error=RuntimeError("connect failed"))
    desc = make_oauth_descriptor()
    assert await probe(desc, "mail", auth=ManagedAuth(connection_id=CID, access_token="at")) is False


async def test_probe_stdio_noauth_env_merges_over_the_descriptor_env(install_client):
    captured = install_client(tools=[])
    desc = make_form_stdio_descriptor().model_copy(
        update={
            "sub_services": {
                "search": SubServiceDescriptor(
                    id="search",
                    display_name="Search",
                    mcp_server=McpServerDescriptor(
                        type="stdio", command="tai-mcp-widgets", env={"api_key": "static", "region": "eu"}
                    ),
                )
            }
        }
    )
    assert await probe(desc, "search", auth=ManagedAuth(connection_id=CID, env={"api_key": "k"})) is True
    cfg = captured["kwargs"]["config"]
    assert cfg["config"]["type"] == "stdio"
    assert cfg["config"]["env"] == {"api_key": "k", "region": "eu"}


async def test_probe_http_oauth_carries_a_lower_cased_bearer_header(install_client):
    captured = install_client(tools=[])
    desc = make_oauth_descriptor()
    await probe(desc, "mail", auth=ManagedAuth(connection_id=CID, access_token="my-token"))
    cfg = captured["kwargs"]["config"]
    assert cfg["config"]["headers"]["authorization"] == "Bearer my-token"
    assert "Authorization" not in cfg["config"]["headers"]


async def test_probe_without_auth_injects_nothing(install_client):
    captured = install_client(tools=[])
    desc = make_oauth_descriptor()
    await probe(desc, "mail")
    cfg = captured["kwargs"]["config"]
    assert not cfg["config"]["headers"]


async def test_probe_http_noauth_header_differing_in_case_collapses_to_one(install_client):
    """A client header whose name differs only in case from a descriptor header replaces it: one header, lower-cased."""
    captured = install_client(tools=[])
    desc = make_form_http_descriptor().model_copy(
        update={
            "sub_services": {
                "main": SubServiceDescriptor(
                    id="main",
                    display_name="Main",
                    mcp_server=McpServerDescriptor(
                        type="http", url="https://httpsvc.test/mcp", extra_headers={"X-Token": "static"}
                    ),
                )
            }
        }
    )
    await probe(desc, "main", auth=ManagedAuth(connection_id=CID, headers={"x-TOKEN": "client"}))
    cfg = captured["kwargs"]["config"]
    assert cfg["config"]["headers"] == {"x-token": "client"}


@pytest.mark.parametrize(("own", "budget"), [(None, 7.0), (60.0, 60.0)])
@pytest.mark.parametrize("held", [True, False])
async def test_a_probe_s_start_has_the_budget_of_the_mounted_server_where_one_is_held(monkeypatch, held, own, budget):
    monkeypatch.setenv("TAI_MCP_MCP_PROBE_TIMEOUT", "7")
    reset_all_settings()
    desc = make_oauth_descriptor()
    settings = MountedServerSettings(connector_id=desc.id, sub_service="mail", probe_timeout_seconds=own)
    with registry.registrations_fresh():
        registry.register_connector(installed(desc))
        server = mounted_server(registry.get_connector(desc.id), "mail", settings, None)
    monkeypatch.setattr(instance.app, "_mounted_servers", {server.title: server} if held else {})
    start = AsyncMock()
    monkeypatch.setattr(probe_mod, "start_listing", start)
    assert await probe(desc, "mail") is True
    assert start.await_args is not None
    assert start.await_args.kwargs["lifetime"] == (budget if held else 7.0)


@pytest.mark.usefixtures("serving_here")
async def test_a_probe_that_stops_waiting_leaves_the_start_running_to_completion(monkeypatch, caplog):
    import asyncio
    import logging
    import threading

    from tai42_skeleton.tools import mcp_start

    cancelled, finished = threading.Event(), threading.Event()

    class _SlowClient(_FakeMcpClient):
        async def list_tools(self):
            try:
                await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finished.set()
            return []

    monkeypatch.setattr(probe_mod, "client_ctx", client_ctx_yielding(_SlowClient()))
    monkeypatch.setattr(probe_mod, "_PROBE_WAIT_SECONDS", 0.05)
    try:
        with caplog.at_level(logging.INFO, logger=probe_mod.__name__):
            assert (
                await probe(make_oauth_descriptor(), "mail", auth=ManagedAuth(connection_id=CID, access_token="at"))
                is False
            )
            assert await asyncio.to_thread(finished.wait, WAIT_TIMEOUT_S)
            await poll_until(lambda: any("finished after its wait" in r.getMessage() for r in caplog.records))
        assert not cancelled.is_set()
        [late] = [r.getMessage() for r in caplog.records if "finished after its wait" in r.getMessage()]
        assert late == f"connectors: probe of {make_oauth_descriptor().id}/mail finished after its wait: listed"
    finally:
        await mcp_start.aclose()


@pytest.mark.usefixtures("serving_here", "loop_resources_released")
async def test_a_server_that_comes_up_later_than_the_clients_connect_bound_is_live(monkeypatch, tmp_path):
    monkeypatch.setattr(probe_mod, "_PROBE_WAIT_SECONDS", WAIT_TIMEOUT_S)
    with stdio_servers_in(tmp_path, monkeypatch) as servers:
        end_every_bounded_connect(monkeypatch)
        launch = McpServerDescriptor(type="stdio", command=sys.executable, args=servers.entry().config.args)
        search = SubServiceDescriptor(id="search", display_name="Search", mcp_server=launch)
        desc = make_form_stdio_descriptor().model_copy(update={"sub_services": {"search": search}})
        assert await probe(desc, "search") is True
