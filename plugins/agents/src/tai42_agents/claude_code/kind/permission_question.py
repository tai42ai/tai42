"""The text of the question that asks the session's person to allow or deny one tool call of the engine's."""

from __future__ import annotations

import json
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.secrets import mask_secrets
from tai42_kit.utils.data.recorded_arguments import recorded_tool_arguments

from tai42_agents.claude_code.engine.protocol import ToolPermission


async def permission_question(asked: ToolPermission) -> str:
    """The tool and its input, with why it is asked about and the path it was stopped at where the engine names them.

    An argument the schema of a platform tool marks a secret reads as the placeholder.
    """
    shown = await _shown_input(asked.platform_tool, asked.tool_input)
    lines = [asked.tool_name, json.dumps(shown, indent=2, ensure_ascii=False)]
    if asked.reason is not None:
        lines.append(f"Reason: {asked.reason}")
    if asked.blocked_path is not None:
        lines.append(f"Blocked path: {asked.blocked_path}")
    return "\n".join(lines)


async def _shown_input(platform_tool: str | None, tool_input: dict[str, Any]) -> dict[str, Any]:
    """``tool_input`` as a record of the call holds it; of a tool the platform does not hold, as given."""
    if platform_tool is None or not await tai42_app.tools.has_tool(platform_tool):
        return tool_input
    return mask_secrets(recorded_tool_arguments(tool_input, await tai42_app.tools.get_tool(platform_tool)))


__all__ = ["permission_question"]
