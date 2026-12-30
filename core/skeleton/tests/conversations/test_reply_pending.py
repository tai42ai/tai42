"""A turn whose visit leaves its target parked records its reply as pending; nothing else does.

The pending mark keeps the turn's held state writes waiting for the record of the run's later
answer instead of settling them on the turn's own silent record.
"""

from __future__ import annotations

import pytest
from tai42_contract.interactions import SuspendedInteraction, VisitOutcome

from tai42_skeleton.conversations.turn.outcome import _ResolvedOutcome, _SilentOutcome, _text_part
from tai42_skeleton.conversations.turn.pairing import _deliver_with_owed_greeting
from tai42_skeleton.conversations.turn.session_turn import SessionTaken
from tai42_skeleton.conversations.turn.tool_turn import _outcome_of_visit

from .conftest import _channel_route, _store, _tool_channel_route

_SENTINEL = SuspendedInteraction(interaction_id="i-1", interaction_ids=["i-1"], caller_interaction_ids=["i-1"])
_TURN: dict[str, object] = {"text": "hi"}


async def test_a_tool_turn_left_parked_is_silent_with_its_reply_pending() -> None:
    outcome = VisitOutcome(action="started", kind="parked", suspended=_SENTINEL)
    mapped = await _outcome_of_visit(_tool_channel_route(), outcome, turn=_TURN, parked=[])
    assert mapped == _SilentOutcome(reply_pending=True)


async def test_a_tool_turn_where_nothing_ran_is_silent_with_no_reply_pending() -> None:
    outcome = VisitOutcome(action="none", kind="none")
    mapped = await _outcome_of_visit(_tool_channel_route(), outcome, turn=_TURN, parked=[])
    assert mapped == _SilentOutcome(reply_pending=False)


async def test_a_tool_turns_silent_reply_has_no_reply_pending() -> None:
    outcome = VisitOutcome(action="started", kind="result", result=None)
    mapped = await _outcome_of_visit(_tool_channel_route(), outcome, turn=_TURN, parked=[])
    assert mapped == _SilentOutcome(reply_pending=False)


@pytest.mark.parametrize(
    "outcome",
    [_SilentOutcome(reply_pending=True), SessionTaken("s-1", "in-1").outcome],
    ids=["a-parked-run", "a-session-s-input"],
)
async def test_a_greeting_on_a_turn_whose_reply_is_to_come_leaves_it_pending(conversations_env, outcome) -> None:
    await _store().record_owed_greeting("th", "Welcome!", carries_pair_code=False, route=_channel_route())
    greeted = await _deliver_with_owed_greeting("th", outcome)
    assert greeted == (_ResolvedOutcome(parts=[_text_part("Welcome!")], reply_pending=True), "th")


@pytest.mark.parametrize("outcome", [_SilentOutcome(), _ResolvedOutcome(parts=[_text_part("hello")])])
async def test_a_greeting_on_an_ended_turn_leaves_nothing_pending(conversations_env, outcome) -> None:
    await _store().record_owed_greeting("th", "Welcome!", carries_pair_code=False, route=_channel_route())
    greeted, _ = await _deliver_with_owed_greeting("th", outcome)
    assert isinstance(greeted, _ResolvedOutcome)
    assert greeted.reply_pending is False
