"""A blocking ``ask`` as a test holds it: the call over MCP that returns the answer it resolves to, or the words that
tell its caller the question was withdrawn."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from tai42_e2e.mcp import McpClient

#: Bounds the end of a wait whose question was withdrawn, far inside the deadline of an ask that sets none.
_WITHDRAWAL_DEADLINE = 30.0


async def ask_over(mcp: McpClient, arguments: dict[str, Any]) -> object:
    """Call ``ask`` with ``arguments`` in a session of ``mcp`` and return the answer it resolves to."""
    async with mcp:
        result = await mcp.call_tool("ask", arguments)
    return result.data.answer


async def withdrawn_ask_over(mcp: McpClient, arguments: dict[str, Any]) -> object:
    """Call ``ask`` as :func:`ask_over` does, for a question to be withdrawn: the words its caller is refused with."""
    with pytest.raises(ToolError) as refused:
        await ask_over(mcp, arguments)
    return str(refused.value)


async def told_withdrawn(asking: asyncio.Task[object], interaction_id: str) -> None:
    """The caller waiting in ``asking``, a :func:`withdrawn_ask_over`, is told its question was cancelled."""
    told = await asyncio.wait_for(asking, timeout=_WITHDRAWAL_DEADLINE)
    assert told == f"Error calling tool 'ask': ask {interaction_id} was withdrawn (cancelled)"


__all__ = ["ask_over", "told_withdrawn", "withdrawn_ask_over"]
