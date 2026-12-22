"""One authorization decision per MCP ``tools/call``, on the ``mcp`` and ``sub-mcp`` doors.

An authenticated call is decided once, on the execution identity the door bound; a call with no
logged-in caller is refused before it runs, whatever tool it names, with the decision's own text.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.sub_mcp_servers import build_sub_mcp_server

_OPERATION = "list_system_kinds"
_PLAIN_TOOL = "echo"
_CALLS = pytest.mark.parametrize(
    ("tool", "arguments"), [(_OPERATION, {}), (_PLAIN_TOOL, {"text": "hi"})], ids=["operation", "plain-tool"]
)
_NO_CALLER = "access denied: no caller identity for an external tool dispatch"


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "routers_modules": ["tai42_skeleton.routers.system_kinds"],
            "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": [_PLAIN_TOOL]}],
            "api_tools": {"enabled": True},
            "default_routers": "none",
        }
    )


def _access_control_on(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Access control on for every decision; each decision past the route pin is counted and allowed."""
    from tai42_skeleton.authz import execution as execution_module
    from tai42_skeleton.tools import dispatch_gate

    check_module = sys.modules["tai42_skeleton.authz.check"]
    settings = AccessControlSettings(enable=True)
    monkeypatch.setattr(check_module, "access_control_settings", lambda: settings)
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: settings)
    monkeypatch.setattr(dispatch_gate, "access_control_settings", lambda: settings)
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
            with bound_caller_identity("alice", is_admin=True):
                async with Client(app._fast_mcp) as client:
                    result = await client.call_tool(_OPERATION, {})
            assert not result.is_error

    asyncio.run(run())
    assert decisions == ["/api/system/kinds"]


@_CALLS
def test_an_mcp_call_with_no_logged_in_caller_is_refused_whatever_tool_it_names(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    decisions = _access_control_on(monkeypatch)

    async def run() -> str:
        async with app.app_context(_manifest()):
            async with Client(app._fast_mcp) as client:
                with pytest.raises(ToolError) as refused:
                    await client.call_tool(tool, arguments)
            return str(refused.value)

    assert asyncio.run(run()) == _NO_CALLER
    assert decisions == []


@_CALLS
def test_a_sub_mcp_call_with_no_logged_in_caller_is_refused_whatever_tool_it_names(
    monkeypatch: pytest.MonkeyPatch, built_sub_mcp_servers: list[Any], tool: str, arguments: dict[str, Any]
) -> None:
    decisions = _access_control_on(monkeypatch)

    async def run() -> str:
        async with app.app_context(_manifest()):
            await build_sub_mcp_server("decision", [tool])
            async with Client(built_sub_mcp_servers[-1]) as client:
                with pytest.raises(ToolError) as refused:
                    await client.call_tool(tool, arguments)
            return str(refused.value)

    assert asyncio.run(run()) == _NO_CALLER
    assert decisions == []
