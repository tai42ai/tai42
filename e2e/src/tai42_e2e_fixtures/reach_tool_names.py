"""The names of the reach of a hundred tools, importable without registering them."""

from __future__ import annotations

from typing import Final

#: The size of the reach, and the prefix of its tools' names.
REACH_TOOLS: Final = 100
REACH_TOOL_PREFIX: Final = "e2e_reach_"


def reach_tool_name(index: int) -> str:
    """The name of the reach's ``index``-th tool."""
    return f"{REACH_TOOL_PREFIX}{index:03d}"


__all__ = ["REACH_TOOLS", "REACH_TOOL_PREFIX", "reach_tool_name"]
