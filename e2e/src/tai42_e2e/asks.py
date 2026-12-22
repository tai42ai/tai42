"""A blocking ``ask`` as a test holds it: the call over MCP that returns the answer it resolves to."""

from __future__ import annotations

from typing import Any

from tai42_e2e.mcp import McpClient


async def ask_over(mcp: McpClient, arguments: dict[str, Any]) -> object:
    """Call ``ask`` with ``arguments`` in a session of ``mcp`` and return the answer it resolves to."""
    async with mcp:
        result = await mcp.call_tool("ask", arguments)
    return result.data.answer


__all__ = ["ask_over"]
