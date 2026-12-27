"""A request put to Claude Code: its answer, its refusal, no answer in time, and a process that failed."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ProcessError

from tai42_agents.claude_code.engine.control_request import (
    RequestRefusedError,
    RequestUnansweredError,
    answer_to,
    send_request,
)

from ._claude_sdk_fake import ScriptedClaude


def _send(script: Callable[[ScriptedClaude], None]) -> dict[str, Any]:
    """The answer to an ``mcp_status`` request of the SDK's client, on a Claude Code that acts as ``script`` says."""

    async def send() -> dict[str, Any]:
        claude = ScriptedClaude()
        script(claude)
        client = claude.client(ClaudeAgentOptions())
        await client.connect()
        try:
            return await send_request(client, {"subtype": "mcp_status"}, 9)
        finally:
            await client.disconnect()

    return asyncio.run(send())


def test_an_answer_is_given_as_claude_code_gave_it() -> None:
    assert _send(lambda claude: claude.answer("mcp_status", {"mcpServers": []})) == {"mcpServers": []}


def test_an_error_response_is_a_refusal_in_claude_codes_words() -> None:
    with pytest.raises(RequestRefusedError, match=r"^not now$"):
        _send(lambda claude: claude.refuse("mcp_status", "not now"))


def test_no_answer_in_time_is_no_refusal() -> None:
    with pytest.raises(RequestUnansweredError, match=r"^Control request timeout: mcp_status$"):
        _send(lambda claude: claude.never_answer("mcp_status"))


def test_a_process_that_failed_is_neither() -> None:
    failure = ProcessError("the process ended", exit_code=1)

    async def fail() -> None:
        raise failure

    with pytest.raises(ProcessError) as raised:
        asyncio.run(answer_to(fail()))

    assert raised.value is failure
