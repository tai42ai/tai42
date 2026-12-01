"""A session's life on the fake kind and the fake sandbox provider: the open, a turn, the attach, the close.

Each principal is an editor-role account acting through a seeded key; a session is its opener's. A
closed session's attach replays its whole log and ends.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import frames, person, state, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_session_opens_runs_a_turn_and_closes_with_its_log_kept(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    opened = await api.post("/api/sessions", json={"agent": agent})
    assert (opened["state"], opened["agent"], opened["network"]) == ("opening", agent, "egress")
    session_id = opened["id"]
    await state(api, session_id, "idle")

    accepted = await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})
    assert accepted["turn"] == 1
    detail = await state(api, session_id, "idle")
    assert detail["usage"]["turns"] == 1

    refused = await api.request_raw("DELETE", f"/api/agents/{agent}")
    assert refused.status_code == 409
    assert refused.json()["error"] == f"agent {agent} has 1 open sessions"

    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    late = await api.request_raw("POST", f"/api/sessions/{session_id}/input", json={"text": "late"})
    assert (late.status_code, late.json()["error"]) == (409, f"session {session_id} is closed")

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
    empty = await api.request_raw("POST", f"/api/sessions/{session_id}/input", json={})
    assert (empty.status_code, empty.json()["error"]) == (400, "empty input")
    malformed = await api.request_raw("GET", f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": "x"})
    assert (malformed.status_code, malformed.json()["error"]) == (400, "Last-Event-ID is not a sequence number")
    unknown = await api.request_raw("GET", f"/api/sessions/{session_id}/events", headers={"Last-Event-ID": "9999"})
    assert (unknown.status_code, unknown.json()["error"]) == (409, "Last-Event-ID 9999 is not in this session's log")
    await api.post(f"/api/sessions/{session_id}/close", json={"force": True})


async def test_a_session_is_its_openers_alone(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner = person(sessions_stack, uniq)
    other = person(sessions_stack, uniq)
    agent = await template(owner, uniq)
    session_id = (await owner.post("/api/sessions", json={"agent": agent}))["id"]
    refused = await other.request_raw("GET", f"/api/sessions/{session_id}")
    assert (refused.status_code, refused.json()["error"]) == (
        404,
        f"session {session_id} is not yours or does not exist",
    )
    await owner.post(f"/api/sessions/{session_id}/close", json={"force": True})
