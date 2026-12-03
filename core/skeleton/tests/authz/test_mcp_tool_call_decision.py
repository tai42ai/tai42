"""One authorization decision per MCP ``tools/call``, on the ``mcp`` and ``sub-mcp`` doors.

An authenticated call is decided once, on the execution identity the door bound; a call with no
logged-in caller is refused a projected operation before it runs, with the decision's own text.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any, cast

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.sub_mcp_app import SubMcpAppRouter
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware

from .._fakes.caller_identity import bound_caller_identity

_OPERATION = "list_system_kinds"
_NO_CALLER = "access denied: no caller identity for an external tool dispatch"


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "routers_modules": ["tai42_skeleton.routers.system_kinds"],
            "api_tools": {"enabled": True},
            "default_routers": "none",
        }
    )


def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Access control on for every decision; each decision past the route pin is counted and allowed."""
    from tai42_skeleton.authz import execution as execution_module

    check_module = sys.modules["tai42_skeleton.authz.check"]
    settings = AccessControlSettings(enable=True)
    monkeypatch.setattr(check_module, "access_control_settings", lambda: settings)
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: settings)
    reset_route_index()
    decisions: list[str] = []

    async def _counted(caller_identity: Any, *_args: Any, **kwargs: Any) -> None:
        decisions.append(kwargs["path"])

    monkeypatch.setattr(check_module, "_authorize_pinned_route", _counted)
    return decisions


def test_an_authenticated_mcp_call_is_decided_once(monkeypatch: pytest.MonkeyPatch) -> None:
    decisions = _access_control_on(monkeypatch)

    async def run() -> None:
        async with app.app_context(_manifest()):
            # Bound as the access decision binds an authenticated request: its caller and its identity.
            token = set_request_user_id("alice")
            try:
                with bound_caller_identity("alice", is_admin=True):
                    async with Client(app._fast_mcp) as client:
                        result = await client.call_tool(_OPERATION, {})
            finally:
                reset_request_user_id(token)
            assert not result.is_error

    asyncio.run(run())
    assert decisions == ["/api/system/kinds"]


def test_an_mcp_call_with_no_logged_in_caller_is_refused_a_projected_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decisions = _access_control_on(monkeypatch)

    async def run() -> str:
        async with app.app_context(_manifest()):
            async with Client(app._fast_mcp) as client:
                with pytest.raises(ToolError) as refused:
                    await client.call_tool(_OPERATION, {})
            return str(refused.value)

    assert asyncio.run(run()) == _NO_CALLER
    assert decisions == []


@pytest.fixture
def built_sub_mcp_servers(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every sub-MCP server a mount builds, in build order."""
    import tai42_skeleton.app.sub_mcp_app as sub_mcp_module

    built: list[Any] = []
    real_fastmcp = sub_mcp_module.FastMCP

    class _Recording(real_fastmcp):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(sub_mcp_module, "FastMCP", _Recording)
    return built


async def _build_sub_mcp_server(slug: str, tools: list[str]) -> None:
    router = cast("SubMcpAppRouter", app.sub_app.mcp_sub_app_router)
    async with router.lifespan(cast("Any", None)):
        await router.register_sub_mcp_app(slug, tools, transport="http")
        assert await router._get_or_build_app(slug) is not None


def test_a_sub_mcp_call_with_no_logged_in_caller_is_refused_a_projected_operation(
    monkeypatch: pytest.MonkeyPatch, built_sub_mcp_servers: list[Any]
) -> None:
    decisions = _access_control_on(monkeypatch)

    async def run() -> str:
        async with app.app_context(_manifest()):
            await _build_sub_mcp_server("decision", [_OPERATION])
            async with Client(built_sub_mcp_servers[-1]) as client:
                with pytest.raises(ToolError) as refused:
                    await client.call_tool(_OPERATION, {})
            return str(refused.value)

    assert asyncio.run(run()) == _NO_CALLER
    assert decisions == []


def test_mcp_tool_edge_middleware_installed_on_main_server() -> None:
    # The MCP ``tools/call`` edge sends every call through the ``run_tool`` seam; the guard is
    # that the main server carries the edge middleware, so no MCP-invoked tool can slip past
    # the runs-index row + trace root.
    assert any(isinstance(m, McpToolEdgeMiddleware) for m in app._fast_mcp.middleware)


def test_mcp_tool_edge_middleware_installed_on_sub_mcp_app(built_sub_mcp_servers: list[Any]) -> None:
    """Every sub-MCP FastMCP built by ``_build_sub_app`` carries ``McpToolEdgeMiddleware``
    (the main server's middleware never reaches a sub-mount), so a preset reached through
    a mount arms the same run lifecycle."""
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fxt", "module": "tests.app._fixtures.plain_tools", "include": ["greet"]}]}
    )

    async def run() -> None:
        async with app.app_context(manifest):
            await _build_sub_mcp_server("http_svc", ["greet"])

    asyncio.run(run())

    assert built_sub_mcp_servers, "no sub-MCP FastMCP was built"
    assert any(
        any(isinstance(m, McpToolEdgeMiddleware) for m in server.middleware) for server in built_sub_mcp_servers
    ), "McpToolEdgeMiddleware not installed on any sub-MCP app"
