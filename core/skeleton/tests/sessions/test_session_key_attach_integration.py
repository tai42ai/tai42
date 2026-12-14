"""A restricted key's attach on a REAL Postgres and Redis: the key reads the turns whose row's ``key`` it is.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.agent_kinds import FinalMessage, MessageFinalEvent, TurnUsage, UsageEvent

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.operations.sessions import get_session, session_open, session_views
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions import attach
from tai42_skeleton.sessions.actor import turn_binds

from .conftest import SessionWorld, attached_frames

pytestmark = pytest.mark.integration

_KEY = "key-of-the-opener"


@pytest.fixture
def key_opened(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> SessionWorld:
    """The world's sessions opened by the restricted key ``_KEY``, whose identity binds."""
    rebuild = turn_binds.rebuild_execution_identity
    rebuild_for_door = turn_binds.rebuild_door_identity

    async def rebuilt(identity_of: str) -> Any:
        return DEPLOYMENT_IDENTITY if identity_of == _KEY else await rebuild(identity_of)

    async def rebuilt_for_door(identity_of: str, *, door: str) -> Any:
        return DEPLOYMENT_IDENTITY if identity_of == _KEY else await rebuild_for_door(identity_of, door=door)

    monkeypatch.setattr(session_open, "acting_key", lambda: _KEY)
    monkeypatch.setattr(turn_binds, "rebuild_execution_identity", rebuilt)
    monkeypatch.setattr(turn_binds, "rebuild_door_identity", rebuilt_for_door)
    return world


async def test_a_key_s_attach_reads_its_session_s_engine_turn_and_not_the_owner_s_turn(
    key_opened: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = key_opened
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="woke up")))
    await turn.emit(UsageEvent(frame_id="fe3", data=TurnUsage(input_tokens=2, output_tokens=1, cost_usd=0.5)))
    await turn.end()
    owner = await world.send(session_id, "from the owner")
    assert owner["turn"] == 2
    await world.until_event(session_id, "turn.ended", count=2)

    monkeypatch.setattr(attach, "restricted_identity", lambda: _KEY)
    monkeypatch.setattr(session_views, "restricted_identity", lambda: _KEY)
    frames = await attached_frames(session_id)
    assert {frame["turn"] for frame in frames} == {0, 1}
    assert [frame["event"] for frame in frames if frame["turn"] == 1] == [
        "turn.started",
        "message.final",
        "usage",
        "turn.ended",
    ]
    assert all(frame["data"].get("input_id") != owner["input_id"] for frame in frames)
    usage = (await get_session(session_id))["usage"]
    assert (usage["turns"], usage["cost_usd"]) == (1, 0.5)


async def test_a_runs_index_prune_leaves_a_key_its_older_turn_and_the_session_its_usage(
    key_opened: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = key_opened
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(UsageEvent(frame_id="fe2", data=TurnUsage(input_tokens=2, output_tokens=1, cost_usd=0.5)))
    await turn.end()
    await world.until_event(session_id, "turn.ended")

    await get_run_index_store().prune(datetime.now(UTC) + timedelta(days=1))

    monkeypatch.setattr(attach, "restricted_identity", lambda: _KEY)
    monkeypatch.setattr(session_views, "restricted_identity", lambda: _KEY)
    frames = await attached_frames(session_id)
    assert [frame["event"] for frame in frames if frame["turn"] == 1] == ["turn.started", "usage", "turn.ended"]
    usage = (await get_session(session_id))["usage"]
    assert (usage["turns"], usage["cost_usd"]) == (1, 0.5)
