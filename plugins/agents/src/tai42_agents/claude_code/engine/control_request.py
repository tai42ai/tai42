"""A request put to the connected Claude Code: its answer, its refusal, or that it gave none in time."""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
from typing import Any

from claude_agent_sdk import ClaudeSDKClient


class RequestRefusedError(Exception):
    """Claude Code answered the request with an error; the text is its own."""


class RequestUnansweredError(Exception):
    """Claude Code gave no answer in time, so it may have acted on the request or may yet."""


async def answer_to[Answer](request: Awaitable[Answer]) -> Answer:
    """The answer to ``request``, a call of the SDK's client that asks Claude Code.

    Raises:
        RequestRefusedError: Claude Code answered with an error.
        RequestUnansweredError: The SDK gave up waiting.
        Exception: The process or its stream failed, as the SDK raises it.
    """
    try:
        return await request
    except Exception as error:
        # The SDK raises a bare ``Exception`` for an error response, and one with a cause for its timeout; any
        # other type is a failure of the process or its stream.
        if type(error) is not Exception:
            raise
        if error.__cause__ is None:
            raise RequestRefusedError(str(error)) from error
        raise RequestUnansweredError(str(error)) from error


async def send_request(client: ClaudeSDKClient, request: Mapping[str, Any], timeout_seconds: float) -> dict[str, Any]:
    """The answer to ``request``, one the SDK's client has no call for, raising as ``answer_to`` does."""
    query: Any = client._query
    return await answer_to(query._send_control_request(request, timeout=timeout_seconds))
