"""A turn whose visit leaves its target parked records its reply as pending; nothing else does.

The pending mark keeps the turn's held state writes waiting for the record of the run's later
answer instead of settling them on the turn's own silent record.
"""

from __future__ import annotations

from tai42_contract.interactions import SuspendedInteraction, VisitOutcome

from tai42_skeleton.conversations.turn.agent_turn import _agent_outcome_of_visit
from tai42_skeleton.conversations.turn.outcome import _SilentOutcome
from tai42_skeleton.conversations.turn.tool_turn import _outcome_of_visit

from .conftest import _channel_route, _tool_channel_route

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


async def test_an_agent_turn_left_parked_is_silent_with_its_reply_pending() -> None:
    outcome = VisitOutcome(action="started", kind="parked", suspended=_SENTINEL)
    mapped = await _agent_outcome_of_visit(_channel_route(), outcome, turn=_TURN, parked=[])
    assert mapped == _SilentOutcome(reply_pending=True)
