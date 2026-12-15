"""An input's turn taken up after a lost holder, on a REAL Postgres and Redis: the kind's ``attach`` answers
``mid_turn`` and the turn reads on, the kind handed the input's text as recorded.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, SessionRuntime

from .conftest import SessionWorld, hold_ended, holder_lost, taken_by_the_next_holder, turn_held_open

pytestmark = pytest.mark.integration


async def test_an_input_turn_taken_up_mid_turn_hands_the_kind_the_input_s_recorded_text(world: SessionWorld) -> None:
    session_id, _, task = await turn_held_open(world, "deploy")
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.turn == 1
    taken_up = world.kind.calls[world.kind.calls.index("attach") :]
    assert [call for call in taken_up if call.startswith("turn ")] == ["turn deploy"]
    assert await world.final_texts(session_id) == ["echo: deploy"]
