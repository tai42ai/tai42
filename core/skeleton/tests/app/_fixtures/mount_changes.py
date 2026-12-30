"""Fixture tool module: tools that change a sub-MCP mount through the registration service."""

from __future__ import annotations

from tai42_contract.app import tai42_app


@tai42_app.tools.tool
async def remove_mount(slug: str) -> bool:
    """Remove the mount ``slug`` and answer whether it was there."""
    from tai42_skeleton.sub_mcp import service

    return await service.unregister_sub_mcp_app(slug)


@tai42_app.tools.tool
async def replace_mount(slug: str, tools: list[str], transport: str) -> str:
    """Register the mount ``slug`` again, serving ``tools``."""
    from tai42_skeleton.sub_mcp import service

    await service.register_sub_mcp_app(slug, tools, transport=transport)
    return "replaced"
