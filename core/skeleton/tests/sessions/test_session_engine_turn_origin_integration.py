"""An engine turn's origin kind on a REAL Postgres and Redis: named at the open, or at ``end(origin_kind)``, never both.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineOrigin,
    EngineState,
    HoldEnded,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.sessions.actor.workers import hold_and_serve

from .conftest import SessionWorld, holder_lost

pytestmark = pytest.mark.integration

_UNNAMED = EngineOrigin(kind=None)
_NAMED = EngineOrigin(kind="scheduled-wakeup")

_CASES = [
    (_UNNAMED, "scheduled-wakeup", {"source": "engine", "kind": "scheduled-wakeup"}),
    (_UNNAMED, None, None),
    (_NAMED, "another-word", None),
    (_NAMED, None, None),
]


async def _origins(world: SessionWorld, session_id: str) -> tuple[object, object]:
    """The turn's ``turn.started`` origin and its ``turn.ended`` origin, ``None`` where that event carries none."""
    (started,) = await world.events_named(session_id, "turn.started")
    (ended,) = await world.events_named(session_id, "turn.ended")
    return started.data["origin"], ended.data.get("origin")


@pytest.mark.parametrize(("opened", "at_end", "ended_origin"), _CASES)
async def test_an_engine_turn_s_origin_kind_is_named_on_one_of_its_two_events_never_both(
    world: SessionWorld, opened: EngineOrigin, at_end: str | None, ended_origin: dict[str, str] | None
) -> None:
    session_id = await world.opened(keep_running=True)
    turn = await world.runtime.open_turn(opened, "fe1")
    await turn.end(at_end)
    assert await _origins(world, session_id) == (opened.model_dump(mode="json"), ended_origin)


@pytest.mark.parametrize(("opened", "at_end", "ended_origin"), _CASES)
async def test_an_engine_turn_taken_up_after_a_lost_holder_names_its_origin_kind_as_its_open_left_it(
    world: SessionWorld, opened: EngineOrigin, at_end: str | None, ended_origin: dict[str, str] | None
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.runtime.open_turn(opened, "fe1")
    await holder_lost(session_id)
    taken_up: asyncio.Future[TurnRuntime] = asyncio.get_running_loop().create_future()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        try:
            taken_up.set_result(await rt.open_turn(_NAMED, "fe1"))
        except (HoldEnded, RuntimeRefused) as refused:
            taken_up.set_exception(refused)
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    assert await hold_and_serve(session_id) is not None
    turn = await asyncio.wait_for(taken_up, timeout=WAIT_TIMEOUT_S)
    await turn.end(at_end)
    assert await _origins(world, session_id) == (opened.model_dump(mode="json"), ended_origin)
