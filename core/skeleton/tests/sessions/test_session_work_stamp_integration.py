"""The open work's id on the log's envelope on a REAL Postgres and Redis: every event of open work carries its
``work_id`` beside ``turn``, never in its ``data``; a turn's own events and the session's carry none.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import pytest
from tai42_contract.agent_kinds import (
    BackgroundFinishedEvent,
    FinalMessage,
    MessageDeltaEvent,
    MessageFinalEvent,
    MessageText,
    TurnUsage,
    UsageEvent,
    WorkFinished,
)

from tai42_skeleton.operations.sessions import close_session

from .conftest import SessionWorld, deltas_published

pytestmark = pytest.mark.integration


async def _working(world: SessionWorld) -> str:
    """A session whose turn 1 started the open work ``w1`` and ended."""
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    return session_id


async def test_a_turn_s_own_events_carry_no_work_id_and_its_work_s_carry_the_work_s(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _working(world)
    published = deltas_published(monkeypatch)
    work = world.runtime.work("w1")

    await work.emit(MessageDeltaEvent(frame_id="fw-delta", data=MessageText(text="part")))
    await work.emit(MessageFinalEvent(frame_id="fw-final", data=FinalMessage(text="the work's words")))
    await work.emit(UsageEvent(frame_id="fw-usage", data=TurnUsage(input_tokens=1, output_tokens=2, cost_usd=0.5)))
    await work.emit(MessageFinalEvent(frame_id=None, data=FinalMessage(text="no frame")))
    await work.emit(BackgroundFinishedEvent(frame_id="fw-end", data=WorkFinished(work_id="w1", ok=True, result="ok")))
    await world.released(session_id)

    stamped = [(event.event, event.turn, event.work_id) for event in await world.events(session_id) if event.turn == 1]
    assert stamped == [
        ("turn.started", 1, None),
        ("background.started", 1, None),
        ("message.final", 1, None),
        ("usage", 1, None),
        ("turn.ended", 1, None),
        ("message.final", 1, "w1"),
        ("usage", 1, "w1"),
        ("error", 1, "w1"),
        ("background.finished", 1, "w1"),
    ]
    assert all(
        "work_id" not in event.data
        for event in await world.events(session_id)
        if event.event not in {"background.started", "background.finished"}
    )
    assert [(delta.turn, delta.work_id, delta.frame()["work_id"]) for delta in published] == [(1, "w1", "w1")]


async def test_a_forced_close_over_open_work_stamps_its_loss_with_the_work_s_id_and_turn(world: SessionWorld) -> None:
    session_id = await _working(world)

    await close_session(session_id, force=True)

    (lost,) = await world.until_event(session_id, "background.lost")
    assert (lost.turn, lost.work_id, lost.data) == (1, "w1", {"work_id": "w1", "cause": "closed"})
    assert lost.frame()["work_id"] == "w1"
