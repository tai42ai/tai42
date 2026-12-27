"""The log's targeted reads on a REAL Postgres: the open turn, a turn's point, a call's result, the newest frame, a
turn's own event.
"""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.sessions.actor.opening import logged_acknowledgement
from tai42_skeleton.sessions.log import (
    bridge_result_of,
    insert_event,
    newest_event,
    newest_frame_id,
    open_turn_started,
    unanswered_bridge_calls,
)
from tai42_skeleton.sessions.turn_points import turn_point_refusal

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


async def _logged(session_id: str, *events: tuple[int, str, dict[str, Any], str | None]) -> None:
    async with skeleton_transaction() as conn:
        for turn, name, data, frame_id in events:
            await insert_event(conn, session_id, turn, name, data, frame_id=frame_id, work_id=None)


async def _logged_for_work(session_id: str, work_id: str, turn: int, name: str, data: dict[str, Any]) -> None:
    async with skeleton_transaction() as conn:
        await insert_event(conn, session_id, turn, name, data, frame_id=None, work_id=work_id)


async def test_a_rewind_drops_the_turns_from_its_point_that_started_before_it(world: SessionWorld) -> None:
    session_id = await world.opened()
    await _logged(
        session_id,
        (1, "turn.started", {}, None),
        (2, "turn.started", {}, None),
        (3, "turn.started", {}, None),
        (0, "session.rewound", {"turn": 2, "files_restored": False}, None),
        (4, "turn.started", {}, None),
    )
    assert await turn_point_refusal(session_id, 1) is None
    dropped = await turn_point_refusal(session_id, 3)
    assert dropped is not None
    assert (dropped.missing, dropped.text) == (False, "turn 3 is not in the conversation: dropped by the rewind to 2")
    assert await turn_point_refusal(session_id, 4) is None
    missing = await turn_point_refusal(session_id, 9)
    assert missing is not None
    assert (missing.missing, missing.text) == (True, f"session {session_id} has no turn 9")


async def test_the_open_turn_is_the_newest_started_with_no_end_of_it_after(world: SessionWorld) -> None:
    session_id = await world.opened()
    assert await open_turn_started(session_id) is None
    await _logged(session_id, (1, "turn.started", {}, None), (1, "turn.ended", {"stopped": False}, None))
    assert await open_turn_started(session_id) is None
    await _logged(session_id, (2, "turn.started", {"origin": {}}, "fe7"), (2, "message.final", {"text": "x"}, "fe8"))
    started = await open_turn_started(session_id)
    assert started is not None
    assert (started.turn, started.frame_id) == (2, "fe7")
    acknowledged = await logged_acknowledgement(session_id)
    assert acknowledged.frame_id == "fe8"
    assert acknowledged.turn is not None
    assert (acknowledged.turn.turn, acknowledged.turn.frame_id) == (2, "fe7")


async def test_the_newest_frame_is_the_kinds_newest_event_and_never_a_row_the_platform_logged_beside(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    await _logged(session_id, (1, "ask", {"ask_id": "a-1"}, "life/1"), (2, "turn.started", {}, "life/2"))
    assert await newest_frame_id(session_id) is None
    await _logged(
        session_id,
        (1, "message.final", {"text": "x"}, "life/4"),
        (1, "ask", {"ask_id": "a-2"}, "life/3"),
        (3, "turn.started", {}, "life/3"),
    )
    assert await newest_frame_id(session_id) == "life/4"
    figures = {"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.5}
    await _logged(session_id, (1, "usage", figures, "life/5"), (3, "usage", figures, None))
    assert await newest_frame_id(session_id) == "life/5"


async def test_a_call_s_result_and_the_calls_with_none_are_read_by_call_id(world: SessionWorld) -> None:
    session_id = await world.opened()
    call = {"name": "t", "arguments": {}}
    await _logged(
        session_id,
        (1, "bridge.call", {"call_id": "c-1", **call}, None),
        (1, "bridge.call", {"call_id": "c-2", **call}, None),
        (1, "bridge.result", {"call_id": "c-1", "name": "t", "ok": True, "result": "r"}, None),
        (1, "usage", {"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.5}, None),
    )
    answered = await bridge_result_of(session_id, "c-1")
    assert answered is not None
    assert answered.data["result"] == "r"
    assert await bridge_result_of(session_id, "c-2") is None
    assert [event.data["call_id"] for event in await unanswered_bridge_calls(session_id)] == ["c-2"]
    usage = await newest_event(session_id, "usage", turn=1)
    assert usage is not None
    assert usage.data["cost_usd"] == 0.5
    assert await newest_event(session_id, "usage", turn=2) is None


async def test_a_turn_s_own_usage_is_the_one_of_its_number_with_no_work_id(world: SessionWorld) -> None:
    session_id = await world.opened()
    await _logged(session_id, (1, "usage", {"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.5}, None))
    await _logged_for_work(session_id, "w-1", 1, "usage", {"input_tokens": 3, "output_tokens": 4, "cost_usd": 0.25})

    own = await newest_event(session_id, "usage", turn=1)
    work = await newest_event(session_id, "usage")

    assert own is not None
    assert (own.data["cost_usd"], own.work_id) == (0.5, None)
    assert work is not None
    assert (work.data["cost_usd"], work.work_id, work.frame()["work_id"]) == (0.25, "w-1", "w-1")
    assert "work_id" not in own.frame()
    assert "work_id" not in work.data
