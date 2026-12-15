"""The delivery of a ``claude_code`` engine's frames on the holder's side: a turn going on across a take-over with its
question's answer handed once and its figures summed once, a relay that ends at the kind's own output bound followed
by the next with every frame written once in order, and a frame past the frame bound read whole from its file."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import TAKE_OVER_DEADLINE, close, event, events_named, lose_the_holder, state
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    engine_home,
    engine_tool_results,
    kind_events,
    played,
    playing,
    sent_turn,
    steps,
    turn_ended,
    written_down,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The kind's bounds of one relay's output and of one frame, small enough for a turn to pass them.
_RELAY_OUTPUT_BYTES = 16384
_FRAME_MAX_BYTES = 4096


@pytest.fixture
def small_relay_stack(claude_agent_stack: TaiStack) -> Iterator[TaiStack]:
    """The set's stack whose relays end at ``_RELAY_OUTPUT_BYTES`` and whose frames spill past ``_FRAME_MAX_BYTES``."""
    settings = {
        "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES": str(_RELAY_OUTPUT_BYTES),
        "TAI_AGENTS_CLAUDE_FRAME_MAX_BYTES": str(_FRAME_MAX_BYTES),
    }
    with deployment_settings(claude_agent_stack, settings):
        yield claude_agent_stack


@pytest.mark.needs("process:restart", "mutable")
async def test_a_turn_across_a_take_over_hands_its_answer_once_and_sums_its_figures_once(
    takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(takeover_stack, uniq, keep_running=True)
    turn = [
        {"figures": {"input_tokens": 10, "output_tokens": 2, "cost_usd": 0.25}},
        {"ask": "Go on?", "answer_format": "text"},
        {"figures": {"input_tokens": 5, "output_tokens": 1, "cost_usd": 0.5}},
        {"event": "message.final", "data": {"text": "done"}},
    ]
    number = await sent_turn(api, session_id, steps(turn))
    raised = await event(api, session_id, "ask")
    lose_the_holder(takeover_stack)
    await api.post(f"/api/interactions/{raised['data']['ask_id']}/answer", json={"answer": "yes"})

    ended = await turn_ended(api, session_id, number, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    (asked,) = await written_down(engine_home(takeover_stack, session_id), "requests", 1)
    assert (asked["end"]["outcome"], asked["end"]["answer"]) == ("answered", "yes")
    assert await kind_events(api, session_id, number) == [
        ("message.final", {"text": "done", "structured": None}),
        ("usage", {"input_tokens": 15, "output_tokens": 3, "cost_usd": 0.75}),
    ]
    assert len(await events_named(api, session_id, "turn.ended")) == 1
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_relay_ended_at_the_kind_s_bound_is_followed_by_the_next_and_each_frame_is_written_once(
    small_relay_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(small_relay_stack, uniq)
    results = engine_tool_results(10, 3000)
    number = await played(api, session_id, results)

    events = await kind_events(api, session_id, number)
    assert events[:-1] == [(step["event"], step["data"]) for step in results]
    assert [name for name, _ in events][-1] == "usage"
    assert "error" not in [name for name, _ in events]
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_frame_past_the_frame_bound_is_read_whole(
    small_relay_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(small_relay_stack, uniq)
    text = "acme " * (2 * _FRAME_MAX_BYTES)
    number = await played(api, session_id, [{"event": "message.final", "data": {"text": text}}])

    assert (await kind_events(api, session_id, number))[0] == ("message.final", {"text": text, "structured": None})
    await close(api, session_id)
