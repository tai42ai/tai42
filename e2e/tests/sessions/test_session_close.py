"""A session's close: a forced close drops the inputs queued behind the turn it stops, and a close whose holder was
lost inside it is completed by the next holder, its open work lost once.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable

import httpx
import pytest

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, respawn_after_the_engine_ended_it
from tai42_e2e.httpapi import refusal_of
from tai42_e2e.session_log import event, events
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_forced_close_drops_the_input_queued_behind_the_turn_it_stops(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.started")
    waiting = await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    assert waiting["turn"] is None

    await close(api, session_id)
    await state(api, session_id, "closed")
    logged = await events(api, session_id)
    (ended,) = [frame for frame in logged if frame["event"] == "turn.ended"]
    assert (ended["turn"], ended["data"]["stopped"]) == (1, True)
    (dropped,) = [frame for frame in logged if frame["event"] == "input.dropped"]
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (waiting["input_id"], "closed")
    names = [frame["event"] for frame in logged]
    assert names.count("turn.started") == 1
    assert names.index("input.dropped") < names.index("session.closed")

    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/agent-version", json={}) == (
        409,
        f"session {session_id} is closed",
    )


async def test_a_close_whose_holder_was_lost_inside_it_is_completed_by_the_next_holder(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"background": True, "lose_worker_at": "shutdown"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "start"})
    await event(api, session_id, "background.started")
    await state(api, session_id, "idle")

    # The fake kind ends the worker inside the close, which can be before the close's answer leaves it.
    with contextlib.suppress(httpx.TransportError):
        await close(api, session_id)
    respawn_after_the_engine_ended_it(sessions_takeover_stack)

    await state(api, session_id, "closed", deadline=TAKE_OVER_DEADLINE)
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("background.lost"), names.count("session.closed")) == (1, 1)
    (lost,) = [frame for frame in logged if frame["event"] == "background.lost"]
    assert (lost["turn"], lost["data"]["cause"]) == (1, "closed")
    assert "session.failed" not in names
    assert not [frame for frame in logged if frame["event"] == "error"]
