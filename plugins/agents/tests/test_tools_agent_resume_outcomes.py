"""A resumed ``tools_agent`` run that ends on a typed, non-fatal outcome resolves its park with it.

A parked run whose resume trips the recursion limit ends with a :class:`RecursionLimitFinal`
instead of an answer: the resume returns it, the super-step is finalized ``terminal`` with it, and
a redelivery of the same answer replays the same typed outcome from the stored resolution.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fakeredis import aioredis
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from tai42_contract.agent import RecursionLimitFinal
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.template import TemplatedText

from tai42_agents._internal.park import agent_resume
from tai42_agents._internal.park.park_binding import agents_park_index

from ._client_tool import client_tool
from ._tools_agent_park_support import ScriptedChatModel, _agent, _ask_call, _AskStandIn, _wire_tools_build
from .conftest import bind_park_index

RECURSION_LIMIT = 8


@pytest.fixture
def fake_park_redis(monkeypatch: pytest.MonkeyPatch) -> aioredis.FakeRedis:
    redis = aioredis.FakeRedis(decode_responses=True)
    bind_park_index(monkeypatch, redis)
    return redis


def _echo_call(n: int) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"id": f"e{n}", "name": "echo", "args": {}}])


def test_a_resume_that_trips_the_recursion_limit_resolves_the_park_with_its_typed_outcome(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The first drive parks on the ask within the limit; the resumed drive then loops on ``echo``
    # until the step ceiling trips.
    saver = InMemorySaver()
    ask = _AskStandIn("i1")
    model = ScriptedChatModel([_ask_call(), *(_echo_call(n) for n in range(20))])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["ask"] = ask.tool()

    def echo() -> str:
        return "again"

    app_tools.client_tools["echo"] = client_tool("echo", echo, description="Echo.")
    agent = _agent()
    expected = RecursionLimitFinal(limit=RECURSION_LIMIT, steps=None)

    async def go() -> None:
        receipt = await agent.run(
            tool_names=["ask", "echo"],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-limit",
            recursion_limit=RECURSION_LIMIT,
        )
        assert isinstance(receipt, SuspendedInteraction)

        assert await agent_resume("i1", "the answer") == expected
        index = agents_park_index()
        entry = await index.read_entry("i1")
        assert entry is not None
        assert index.tombstone_kind(entry) == "resolved"
        # A redelivery of the answer replays the stored typed outcome; the graph is not driven again.
        assert await agent_resume("i1", "the answer") == expected

    asyncio.run(go())
