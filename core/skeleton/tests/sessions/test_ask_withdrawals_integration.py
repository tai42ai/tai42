"""A session ask withdrawn while its turn goes on, on a REAL Postgres and Redis: the session runs again.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat, AskAnswer
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.interactions.ask.prepared import AskDraft
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .conftest import SessionWorld, holder_lost, notifications_on_the_real_redis, taken_by_the_next_holder

pytestmark = pytest.mark.integration

_ASKS = "ask_probe_withdrawals"


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def test_a_raise_whose_persist_fails_leaves_the_turn_running(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")

    async def persist_refused(self: AskDraft) -> Any:
        raise RuntimeError("the store refused the ask")

    monkeypatch.setattr(AskDraft, "persist", persist_refused)
    with pytest.raises(RuntimeError, match="the store refused the ask"):
        await world.runtime.ask("go on?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-ask")

    (withdrawn,) = await world.events_named(session_id, "ask.withdrawn")
    assert withdrawn.data["cause"] == "failed"
    assert await world.state(session_id) == "running"
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")


async def test_a_lost_call_s_ask_withdrawn_while_the_engine_keeps_the_turn_leaves_it_running(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world

    @tai42_app.tools.tool(force=True)
    async def ask_probe_withdrawals(question: str) -> Any:
        """Ask the session's owner ``question`` and return the answer."""
        answered = await tai42_app.interactions.ask(question)
        assert isinstance(answered, AskAnswer)
        return answered.answer

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["ask_probe_*"]')
    reset_all_settings()
    notifications_on_the_real_redis(monkeypatch)
    try:
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "which one?"})]
        session_id = await world.opened()
        await world.turn_held(session_id, "pick")
        (asked,) = await world.until_event(session_id, "ask")
        assert await world.state(session_id) == "waiting"
        world.kind.bridge_calls = []

        async def mid_turn(rt: Any, acknowledged: Acknowledged) -> EngineState:
            return "mid_turn"

        monkeypatch.setattr(world.kind, "attach", mid_turn)
        await holder_lost(session_id)
        await taken_by_the_next_holder(session_id)

        (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
        assert withdrawn.data == {"ask_id": asked.data["ask_id"], "cause": "worker lost"}
        assert await world.state(session_id) == "running"
        world.kind.hold_turn.set()
        await world.until_event(session_id, "turn.ended")
    finally:
        tai42_app.tools.remove_tool(_ASKS)
