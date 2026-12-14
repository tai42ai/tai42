"""The platform's tools in an engine life: the holder's side of them, and what its Claude Code has of them."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from tai42_agents.claude_code.engine.protocol import (
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    ReachTool,
    TurnFrame,
)

from ._claude_turn_engine import turn_frame
from ._engine_home import DEADLINE_SECONDS
from ._engine_life import Holder, Life, end_of, sent

STATUS = ReachTool(name="status", description="Read a status")
EVENTS = ReachTool(name="events", description="List the events")


def turn(number: int, *reach: ReachTool) -> TurnFrame:
    return replace(turn_frame(number), reach=list(reach))


def described(name: str) -> DescribeResultFrame:
    return DescribeResultFrame(name=name, definition={"name": name, "description": f"The {name}", "schema": {}})


def call_result(call: CallFrame, result: str) -> CallResultFrame:
    return CallResultFrame(call_id=call.call_id, ok=True, result=result)


def tool_text(answer: dict[str, Any]) -> tuple[str, bool]:
    (content,) = answer["content"]
    return content["text"], answer["isError"]


async def listed(life: Life) -> list[str]:
    async with asyncio.timeout(DEADLINE_SECONDS):
        return [tool["name"] for tool in await life.claude.list_tools("tai42")]


async def a_turn_with_a_tool(life: Life, holder: Holder, number: int = 1) -> str:
    """Run a turn to where Claude Code has listed its one tool, and return its message's uuid."""
    described_before = len(sent(holder, DescribeFrame))
    holder.send(turn(number, STATUS))
    uuid = await life.next_message()
    listing = asyncio.create_task(listed(life))
    await holder.next(DescribeFrame, described_before + 1)
    holder.send(described("status"))
    assert await end_of(listing) == ["status"]
    return uuid
