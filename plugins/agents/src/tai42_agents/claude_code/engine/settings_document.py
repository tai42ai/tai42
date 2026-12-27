"""Whether a connected Claude Code runs on the settings document it was started with."""

from __future__ import annotations

from typing import Final

from claude_agent_sdk import ClaudeSDKClient

from .control_request import RequestRefusedError, RequestUnansweredError, send_request
from .env_prefix import ENV_PREFIX

#: Claude Code's name for the settings its command line gives.
_DOCUMENT_SOURCE: Final = "flagSettings"

_NOT_TOLD: Final = "Claude Code did not tell which settings it runs on"


async def refused_settings(client: ClaudeSDKClient, timeout_seconds: float) -> str | None:
    """Why the process ``client`` is connected to does not run on its settings document; ``None`` where it does.

    Claude Code drops the whole document for one value it cannot read, its permission rules with it, and starts.
    """
    try:
        answer = await send_request(client, {"subtype": "get_settings"}, timeout_seconds)
    except RequestRefusedError as refused:
        return f"{_NOT_TOLD}: {refused}"
    except RequestUnansweredError:
        return f"{_NOT_TOLD}: no answer within {ENV_PREFIX}EXEC_TIMEOUT_SECONDS ({timeout_seconds})"
    if any(source["source"] == _DOCUMENT_SOURCE for source in answer.get("sources", [])):
        return None
    faults = [f"{fault['path']}: {fault['message']}" for fault in answer.get("errors", [])]
    return f"Claude Code refused its settings: {'; '.join(faults) or 'it names no fault'}"
