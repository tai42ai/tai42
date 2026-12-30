"""How Claude Code names the platform's tools: by the MCP server that lists them."""

from __future__ import annotations

import re
from typing import Final

BRIDGE_SERVER_NAME: Final = "tai42"

#: What Claude Code puts before the name of each tool of that server.
BRIDGE_TOOL_PREFIX: Final = f"mcp__{BRIDGE_SERVER_NAME}__"

_RESPELLED: Final = re.compile(r"[^a-zA-Z0-9_-]")


def engine_tool_name(name: str) -> str:
    """Claude Code's name of the platform's tool ``name``: each UTF-16 unit it cannot spell is an underscore."""
    return BRIDGE_TOOL_PREFIX + _RESPELLED.sub(lambda char: "_" * (len(char[0].encode("utf-16-le")) // 2), name)
