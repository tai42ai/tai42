"""A holder lost inside a kind's act, the engine presenting what the log has not acknowledged to the next holder.

The fake kind ends its own worker at the point its script names, once per session, and its engine
keeps its state in the workspace: the frames of the turn it runs and the event it raised. The test
respawns the worker; the next holder's ``attach`` is handed what the log holds, which the fake kind
writes to the workspace for the files door to read, and the engine presents again only what came
after it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import (
    TAKE_OVER_DEADLINE,
    close,
    event,
    events,
    final_text,
    opened,
    person,
    respawn_after_the_engine_ended_it,
    state,
    template,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.engine_state import ATTACHED_FILE

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def _attached(api: ApiClient, session_id: str) -> dict[str, Any]:
    """What the next holder's ``attach`` handed the fake kind."""
    return json.loads((await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ATTACHED_FILE}")).content)


def _named(logged: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [frame for frame in logged if frame["event"] == name]


def _engine_turns(logged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [frame for frame in _named(logged, "turn.started") if frame["data"]["origin"]["source"] == "engine"]


@pytest.mark.parametrize("loss", ["message.final", "usage"])
async def test_a_turn_s_frame_written_before_the_holder_was_lost_is_presented_once(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str], loss: str
) -> None:
    api = person(sessions_takeover_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"lose_worker_at": loss}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})
    respawn_after_the_engine_ended_it(sessions_takeover_stack)
    await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    detail = await state(api, session_id, "idle")
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("turn.started"), names.count("message.final"), names.count("usage")) == (1, 1, 1)
    assert names.count("turn.ended") == 1
    assert await final_text(api, session_id, 1) == "echo: hello"
    assert detail["usage"] == {"turns": 1, "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}
    (lost_after,) = _named(logged, loss)
    assert await _attached(api, session_id) == {
        "frame_id": lost_after["frame_id"],
        "turn": {"turn": 1, "frame_id": None},
        "asks": [],
    }
    await close(api, session_id)


async def test_a_work_s_frame_written_before_the_holder_was_lost_is_presented_once(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"background": True, "lose_worker_at": "background.finished"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.ended")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    respawn_after_the_engine_ended_it(sessions_takeover_stack)
    await event(api, session_id, "turn.ended", count=2, deadline=TAKE_OVER_DEADLINE)
    detail = await state(api, session_id, "idle")
    logged = await events(api, session_id)
    (finished,) = _named(logged, "background.finished")
    assert finished["turn"] == 1
    assert [frame["turn"] for frame in _named(logged, "message.final")] == [1, 2]
    assert [frame["turn"] for frame in _named(logged, "usage")] == [1, 2]
    assert await final_text(api, session_id, 2) == "echo: two"
    assert detail["usage"] == {"turns": 2, "input_tokens": 2, "output_tokens": 2, "cost_usd": 0.0}
    attached = await _attached(api, session_id)
    assert (attached["frame_id"], attached["turn"]) == (finished["frame_id"], {"turn": 2, "frame_id": None})
    await close(api, session_id)


async def test_an_engine_turn_opened_before_the_holder_was_lost_is_taken_up_by_its_frame(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_event": "noticed", "lose_worker_at": "turn.started"}
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    session_id = str((await api.post("/api/sessions", json={"agent": agent}))["id"])
    respawn_after_the_engine_ended_it(sessions_takeover_stack)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    await state(api, session_id, "idle")
    logged = await events(api, session_id)
    (started,) = _engine_turns(logged)
    names = [frame["event"] for frame in logged]
    assert (names.count("turn.started"), names.count("turn.ended"), names.count("message.final")) == (1, 1, 1)
    assert await final_text(api, session_id, started["turn"]) == "engine: noticed"
    attached = await _attached(api, session_id)
    assert (attached["frame_id"], attached["turn"]) == (
        started["frame_id"],
        {"turn": started["turn"], "frame_id": started["frame_id"]},
    )
    await close(api, session_id)


async def test_an_engine_turn_command_the_lost_holder_never_took_is_refused_and_presented_again(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_event": "noticed", "engine_event_at": "rewind", "lose_worker_at": "engine_turn"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.ended")
    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
    respawn_after_the_engine_ended_it(sessions_takeover_stack)
    await event(api, session_id, "turn.ended", count=2, deadline=TAKE_OVER_DEADLINE)
    await state(api, session_id, "idle")
    logged = await events(api, session_id)
    (started,) = _engine_turns(logged)
    (refused,) = _named(logged, "error")
    assert refused["turn"] == 0
    assert refused["data"] == {
        "code": "engine_turn_refused",
        "message": f"engine turn {started['frame_id']} was lost with its worker",
    }
    assert refused["seq"] < started["seq"]
    assert len(_named(logged, "session.rewound")) == 1
    assert (await _attached(api, session_id))["turn"] is None
    await close(api, session_id)
