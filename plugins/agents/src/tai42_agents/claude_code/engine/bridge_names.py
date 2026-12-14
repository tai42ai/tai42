"""How Claude Code names the platform's tools: by the MCP server that lists them."""

from __future__ import annotations

from typing import Final

BRIDGE_SERVER_NAME: Final = "tai42"

#: What Claude Code puts before the name of each tool of that server.
BRIDGE_TOOL_PREFIX: Final = f"mcp__{BRIDGE_SERVER_NAME}__"
