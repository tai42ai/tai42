"""One MCP ``tools/call`` handed to the edge's middleware, as the process app's main server hands it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.base import ToolResult

from tai42_skeleton.app.instance import app
from tai42_skeleton.tools.mcp_edge import McpToolEdgeMiddleware


async def _not_called(_context: object) -> Any:
    raise AssertionError("the edge runs a tool through the run_tool seam alone")


async def edge_call(
    name: str, arguments: dict[str, Any] | None, *, edge: McpToolEdgeMiddleware | None = None, server: Any = None
) -> ToolResult:
    """The result of a client's call of ``name`` on ``server``, the main one if none is given, at its ``edge``."""
    context = SimpleNamespace(
        message=SimpleNamespace(name=name, arguments=arguments),
        fastmcp_context=SimpleNamespace(fastmcp=server or app._fast_mcp, request_context=None),
    )
    edge = edge or McpToolEdgeMiddleware(app, door="mcp")
    return await edge.on_call_tool(cast(MiddlewareContext[Any], context), _not_called)
