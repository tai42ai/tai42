"""An operation whose route the deployment does not serve is no tool.

It is not listed, and a call of it reads the unknown-tool answer, with access control on and
off, at every door a tool is listed by (the live tool surface, an MCP client's ``tools/list``)
and called by (the in-process dispatch, an MCP client's ``tools/call``, the request caller's
decision the submit and schedule-create doors take). The per-call decision resolves a name
against the projected tools only, so a registered operation the projection left out is no
operation to it.
"""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client

from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.caller import authorize_caller_tool_call
from tai42_skeleton.authz.resolver import resolve_dispatch
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores
from ..app._fixtures.reload import reload_with

# None of these operations' routers is mounted below: ``list_channels`` is on the default
# surface, ``create_api_key`` is included, ``list_scopes`` is neither.
_UNSERVED = ("list_channels", "create_api_key", "list_scopes")

_CONFIG_ROUTER = "tai42_skeleton.routers.config"
_CONFIG_OPERATION = "read_mode"


def _seed_access_control(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    set_access_control(monkeypatch, enable=enable)
    pg = FakeAccessControlPg()
    pg.add_policy("alice", scopes=["*"])
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    reset_route_index()


def _manifest(*routers: str) -> Manifest:
    return Manifest.model_validate(
        {
            "api_tools": {"enabled": True, "include": ["create_api_key"]},
            "routers_modules": list(routers),
            "default_routers": "none",
        }
    )


async def _decide(name: str) -> None:
    await authorize_caller_tool_call(name, {}, tool_registry=app._tool_registry, preset_manager=app.preset_manager)


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("enable", [True, False], ids=["access-control-on", "access-control-off"])
def test_an_operation_whose_route_is_not_served_is_not_listed_and_its_call_is_an_unknown_tool(
    monkeypatch: pytest.MonkeyPatch, enable: bool
) -> None:
    _seed_access_control(monkeypatch, enable=enable)

    async def run() -> None:
        async with app.app_context(_manifest()):
            live = await app.tools.get_tools()
            # The client's session runs under the caller logged in when it opens.
            with bound_caller_identity("alice"):
                async with Client(app._fast_mcp) as client:
                    listed = {tool.name for tool in await client.list_tools()}
                    for name in _UNSERVED:
                        answer = await client.call_tool_mcp(name, {})
                        assert answer.isError
                        texts = [getattr(block, "text", None) for block in answer.content]
                        assert texts == [f"Unknown tool: {name!r}"]
                        with pytest.raises(UnknownToolError):
                            await app.tools.run_tool(name, {})
                        await _decide(name)
                        assert resolve_dispatch(name, {}, tool_registry=None, preset_manager=None) is None
                        assert name not in live
                        assert name not in listed

    asyncio.run(run())


@pytest.mark.usefixtures("door_context")
def test_a_reload_that_drops_a_router_drops_its_operations_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_access_control(monkeypatch, enable=True)

    async def run() -> None:
        async with app.app_context(_manifest(_CONFIG_ROUTER)):
            assert _CONFIG_OPERATION in await app.tools.get_tools()
            assert resolve_dispatch(_CONFIG_OPERATION, {}, tool_registry=None, preset_manager=None) is not None

            await reload_with(app, _manifest())

            assert _CONFIG_OPERATION not in await app.tools.get_tools()
            assert resolve_dispatch(_CONFIG_OPERATION, {}, tool_registry=None, preset_manager=None) is None
            with bound_caller_identity("alice"), pytest.raises(UnknownToolError):
                await app.tools.run_tool(_CONFIG_OPERATION, {})

    asyncio.run(run())


@pytest.mark.usefixtures("door_context")
def test_a_call_on_a_retired_generations_server_is_refused_once_a_reload_drops_its_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A session opened on the retired generation's server drains on it after the swap; its call
    # is decided against the committed generation, which no longer makes the operation a tool.
    _seed_access_control(monkeypatch, enable=True)

    async def run() -> None:
        async with app.app_context(_manifest(_CONFIG_ROUTER)):
            with bound_caller_identity("alice"):
                async with Client(app._fast_mcp) as client:
                    assert not (await client.call_tool_mcp(_CONFIG_OPERATION, {})).isError

                    await reload_with(app, _manifest())

                    answer = await client.call_tool_mcp(_CONFIG_OPERATION, {})
                    texts = [getattr(block, "text", None) for block in answer.content]
                    assert answer.isError, texts
                    assert texts == [f"Unknown tool: {_CONFIG_OPERATION!r}"]
                    assert answer.structuredContent is None

    asyncio.run(run())
