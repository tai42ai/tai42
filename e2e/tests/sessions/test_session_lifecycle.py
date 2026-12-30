"""A session's life on the fake kind and the fake sandbox provider: the open, a turn, the attach, the close.

Each principal is an editor-role account acting through a seeded key; a session is its opener's. A
closed session's attach replays its whole log and ends.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.manifests.sessions import SESSIONS_NETWORK_CEILING
from tai42_e2e.session_log import frames, turn_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import person, template
from tai42_e2e.session_store import hold_released
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: What a session opened under no named profile keeps of the default one, on the most network its opener reaches.
_DEFAULT_PROFILE_SNAPSHOT = {
    "sandbox_profile": "default",
    "network": SESSIONS_NETWORK_CEILING,
    "cpu": None,
    "memory_mb": None,
    "disk_class": None,
    "idle_seconds": 1800,
}


async def test_a_session_opens_runs_a_turn_and_closes_with_its_log_kept(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    opened = await api.post("/api/sessions", json={"agent": agent})
    assert (opened["state"], opened["agent"]) == ("opening", agent)
    assert {name: opened[name] for name in _DEFAULT_PROFILE_SNAPSHOT} == _DEFAULT_PROFILE_SNAPSHOT
    session_id = opened["id"]
    await state(api, session_id, "idle")

    await hold_released(sessions_stack, session_id)
    accepted = await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})
    assert accepted["turn"] == 1
    await turn_reply(api, session_id)
    detail = await state(api, session_id, "idle")
    assert detail["usage"]["turns"] == 1

    assert await refusal_of(api, "DELETE", f"/api/agents/{agent}") == (409, f"agent {agent} has 1 open sessions")

    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/input", json={"text": "late"}) == (
        409,
        f"session {session_id} is closed",
    )

    attach = await api.request_raw("GET", f"/api/sessions/{session_id}/events")
    events = [frame["event"] for frame in frames(attach.text)]
    assert events[0] == "session.opened"
    assert events.index("turn.started") < events.index("message.final") < events.index("turn.ended")
    assert events[-1] == "session.closed"
    final = next(frame for frame in frames(attach.text) if frame["event"] == "message.final")
    assert final["data"]["text"] == "echo: hello"


async def test_an_empty_input_and_an_unknown_resume_point_are_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/input", json={}) == (400, "empty input")
    assert await refusal_of(api, "GET", f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": "x"}) == (
        400,
        "Last-Event-ID is not a sequence number",
    )
    assert await refusal_of(api, "GET", f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": "9999"}) == (
        409,
        "Last-Event-ID 9999 is not in this session's log",
    )
    await api.post(f"/api/sessions/{session_id}/close", json={"force": True})


async def test_a_session_is_its_openers_alone(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner = person(sessions_stack, uniq)
    other = person(sessions_stack, uniq)
    agent = await template(owner, uniq)
    session_id = (await owner.post("/api/sessions", json={"agent": agent}))["id"]
    assert await refusal_of(other, "GET", f"/api/sessions/{session_id}") == (
        404,
        f"session {session_id} is not yours or does not exist",
    )
    await owner.post(f"/api/sessions/{session_id}/close", json={"force": True})
