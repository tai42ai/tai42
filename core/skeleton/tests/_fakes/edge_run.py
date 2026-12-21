"""A tool's run as the MCP edge makes it, for a tool no app serves."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.base import Tool, ToolResult

from tai42_skeleton.tools.binding.in_process_run import in_process_answer, in_process_body
from tai42_skeleton.tools.mcp_edge import wire_result


async def edge_run(tool: Tool, arguments: Mapping[str, Any]) -> ToolResult:
    """The result a client reads of one run of ``tool`` on ``arguments``."""
    returned = await in_process_body(tool.name, tool, FastMCP("edge"))(arguments)
    return wire_result(tool, returned, await in_process_answer(tool.name, tool, returned))
