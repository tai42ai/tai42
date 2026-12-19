"""The tools surface a preset bind reads, over one tool."""

from __future__ import annotations

from fastmcp.tools import Tool


class OneToolTools:
    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    async def get_tool(self, key: str) -> Tool:
        assert key == self._tool.name
        return self._tool
