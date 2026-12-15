"""What the engine's system prompt says beside Claude Code's own: how a hosted session differs from a machine."""

from __future__ import annotations

from typing import Final

from .bridge_names import BRIDGE_SERVER_NAME

APPENDED_TEXT: Final = f"""\
You run inside a hosted session of this platform. The project is /workspace, shared with the person through the
platform; your own home is /home/sandbox and is private to this session. The platform's tools are the MCP server
"{BRIDGE_SERVER_NAME}": call them as any tool. Files the person sends you are under /workspace/.inbox/<turn>/. \
To ask the person
something, use AskUserQuestion; to have a plan approved, use plan mode. Background commands and agents keep running
after your reply and their results reach the person when they finish."""
