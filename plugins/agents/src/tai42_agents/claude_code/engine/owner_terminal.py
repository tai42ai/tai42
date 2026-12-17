"""The owner terminal: Remote Control, started on the connected Claude Code process, or the text of its refusal."""

from __future__ import annotations

from typing import Any, Final

from claude_agent_sdk import ClaudeSDKClient

from .env_prefix import ENV_PREFIX
from .protocol import ConnectionSignin, SettingSignin

_NO_ANSWER: Final = (
    f"the engine did not answer the owner terminal's start within {ENV_PREFIX}EXEC_TIMEOUT_SECONDS ({{timeout}})"
)
_NEEDS_SIGNIN: Final = (
    "the owner terminal needs the Claude sign-in; this session runs on {signin}: "
    "connect claude_code with the Claude sign-in"
)

#: How the SDK's exception for a request the binary did not answer in time begins.
_SDK_TIMEOUT_PREFIX: Final = "Control request timeout:"


async def start_owner_terminal(client: ClaudeSDKClient, name: str, timeout_seconds: float) -> str | None:
    """Start Remote Control under ``name`` on the process ``client`` is connected to.

    Returns:
        ``None`` where it started, else why not: the binary's text, or the kind's where no answer came in time.
    """
    query: Any = client._query
    request = {"subtype": "remote_control", "enabled": True, "name": name}
    try:
        await query._send_control_request(request, timeout=timeout_seconds)
    except Exception as error:
        # The SDK raises a bare ``Exception`` for an error response and for its timeout; any other type is a
        # failure of the process or its stream, which is no answer to the request.
        if type(error) is not Exception:
            raise
        text = str(error)
        return _NO_ANSWER.format(timeout=timeout_seconds) if text.startswith(_SDK_TIMEOUT_PREFIX) else text
    return None


def refused_for_signin(signin: ConnectionSignin | SettingSignin) -> str:
    """Why a session whose sign-in is not the Claude sign-in has no owner terminal."""
    label = signin.label if isinstance(signin, ConnectionSignin) else "the deployment's credential"
    return _NEEDS_SIGNIN.format(signin=label)
