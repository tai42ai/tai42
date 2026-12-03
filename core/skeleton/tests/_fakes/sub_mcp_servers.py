"""Build a sub-MCP server through the process app's own router."""

from __future__ import annotations

from typing import Any, cast

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.sub_mcp_app import SubMcpAppRouter


async def build_sub_mcp_server(slug: str, tools: list[str]) -> None:
    """Register a mount of ``tools`` under ``slug`` and build its server, inside the router's lifespan."""
    router = cast("SubMcpAppRouter", app.sub_app.mcp_sub_app_router)
    async with router.lifespan(cast("Any", None)):
        await router.register_sub_mcp_app(slug, tools, transport="http")
        assert await router._get_or_build_app(slug) is not None
