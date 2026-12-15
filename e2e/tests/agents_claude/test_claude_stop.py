"""A stop of a ``claude_code`` turn on the holder's side: the stop's ``interrupt`` reaching the engine and the turn
ended stopped at the engine's ``turn_done``, with the result read under it or with none, a prompt queued behind it
running as the next turn, a question the turn asked withdrawn, and a turn of the engine's own stopped as a platform
turn is."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import close, event, state
from tai42_e2e.stack import TaiStack

from ._claude_support import engine_home, kind_events, playing, sent_turn, steps, turn_ended, written_down

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_STOPPED = {"text": "stopped", "structured": None}
_NO_FIGURES = {"input_tokens": None, "output_tokens": None, "cost_usd": None}


async def test_a_stopped_turn_reaches_the_engine_and_ends_stopped_at_its_turn_done(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    turn = [{"interrupted": True}, {"event": "message.final", "data": {"text": "stopped"}}]
    number = await sent_turn(api, session_id, steps(turn))
    await event(api, session_id, "turn.started")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    ended = await turn_ended(api, session_id, number)
    assert ended["data"]["stopped"] is True
    assert "cause" not in ended["data"]
    assert await kind_events(api, session_id, number) == [("message.final", _STOPPED), ("usage", _NO_FIGURES)]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_stopped_turn_the_engine_ends_with_no_result_ends_with_its_figures_unknown_and_no_final(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    number = await sent_turn(api, session_id, steps([{"interrupted": True}]))
    await event(api, session_id, "turn.started")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    assert (await turn_ended(api, session_id, number))["data"]["stopped"] is True
    assert await kind_events(api, session_id, number) == [("usage", _NO_FIGURES)]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_prompt_queued_behind_a_stopped_turn_runs_as_the_next_turn(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    first = await sent_turn(api, session_id, steps([{"interrupted": True}]))
    await event(api, session_id, "turn.started")
    queued = await api.post(f"/api/sessions/{session_id}/input", json={"text": "queued"})
    assert queued["turn"] is None
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": first}

    assert (await turn_ended(api, session_id, first))["data"]["stopped"] is True
    assert (await turn_ended(api, session_id, first + 1))["data"]["stopped"] is False
    stopped, ran = await written_down(engine_home(claude_agent_stack, session_id), "turns", 2)
    assert (stopped["frame"]["turn"], ran["frame"]["turn"]) == (first, first + 1)
    assert ran["frame"]["input"]["text"] == "queued"
    await close(api, session_id)


async def test_a_stop_while_the_turn_asks_withdraws_the_question_and_hands_the_engine_its_withdrawal(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq)
    asked = {"ask": "Which region?", "answer_format": "text"}
    number = await sent_turn(api, session_id, steps([asked, {"interrupted": True}]))
    ask_id = (await event(api, session_id, "ask"))["data"]["ask_id"]
    await state(api, session_id, "waiting")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    assert (await turn_ended(api, session_id, number))["data"]["stopped"] is True
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "stopped"}
    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert (ended["end"]["outcome"], ended["end"]["cause"]) == ("withdrawn", "stopped")
    await close(api, session_id)


async def test_a_turn_of_the_engine_s_own_is_stopped_as_a_platform_turn_is(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True)
    own = {"engine_turn": "channel", "turn": [{"interrupted": True}]}
    number = await sent_turn(api, session_id, steps(after=[own]))
    await turn_ended(api, session_id, number)
    (opened,) = await written_down(engine_home(claude_agent_stack, session_id), "engine-turns", 1)
    engine_turn = opened["turn"]
    assert engine_turn == number + 1
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": engine_turn}

    assert (await turn_ended(api, session_id, engine_turn))["data"]["stopped"] is True
    await state(api, session_id, "idle")
    await close(api, session_id)
