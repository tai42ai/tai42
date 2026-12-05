"""The tools and agents surfaces a preset bind reads, over one tool and a set of agent names."""

from __future__ import annotations

from typing import Any

from fastmcp.tools import Tool


class OneToolTools:
    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    async def get_tool(self, key: str) -> Tool:
        assert key == self._tool.name
        return self._tool


class NamedAgents:
    def __init__(self, names: tuple[str, ...]) -> None:
        self._names = names

    def all_agents(self) -> dict[str, Any]:
        # Only the keys are read by the bind kernel (agent-base detection).
        return {name: object() for name in self._names}
