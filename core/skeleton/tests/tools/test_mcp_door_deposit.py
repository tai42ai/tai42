"""An MCP ``tools/call`` runs under its serving surface's door: ``mcp`` at the serving core, ``sub-mcp`` at a mount.

Both surfaces deposit through the one MCP tool edge middleware, with no thread, and with no subject
where the call names none.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from fastmcp import Client, FastMCP
from starlette.applications import Starlette

from tai42_skeleton.app import sub_mcp_app as sub_mcp_app_module
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.sub_mcp_app import SubMcpAppRouter
from tai42_skeleton.manifest import Manifest

_MANIFEST = Manifest.model_validate(
    {
        "tools": [
            {"title": "door context", "module": "tests.tools._door_context_tools", "include": ["read_door_context"]}
        ]
    }
)
_UNDER_NO_SUBJECT = {"thread": None, "has_subject": False, "actor": None}

pytestmark = pytest.mark.usefixtures("as_the_platform")


async def _call(server: FastMCP) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool("read_door_context", {})
    return cast("dict[str, Any]", result.structured_content)


async def test_a_serving_core_call_runs_under_the_mcp_door() -> None:
    async with app.app_context(_MANIFEST):
        assert await _call(app._fast_mcp) == {"door": "mcp", **_UNDER_NO_SUBJECT}


async def test_a_sub_mcp_mount_call_runs_under_the_sub_mcp_door(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[FastMCP] = []

    class _RecordedFastMCP(FastMCP):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(sub_mcp_app_module, "FastMCP", _RecordedFastMCP)
    async with app.app_context(_MANIFEST):
        router = cast("SubMcpAppRouter", app.sub_app.mcp_sub_app_router)
        async with router.lifespan(cast("Starlette", None)):
            await router.register_sub_mcp_app("door_probe", ["read_door_context"], transport="stdio")
            await router._get_or_build_app("door_probe")  # pyright: ignore[reportPrivateUsage]
            [mount] = built
            assert await _call(mount) == {"door": "sub-mcp", **_UNDER_NO_SUBJECT}
