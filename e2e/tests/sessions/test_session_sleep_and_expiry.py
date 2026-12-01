"""The clock's acts on a session: the idle sleep and the wake an input makes, and the expiry at the lifetime limit.

The sets run on the clock stack: a session sleeps ``SESSIONS_CLOCK_IDLE_SECONDS`` after its last act and expires
``SESSIONS_CLOCK_LIFETIME_SECONDS`` after its open.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.session_driving import close, event, events, final_text, opened, person, state, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long the walk's sleep of an idle session is waited for.
SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 15.0

#: How long the walk's expiry of a session is waited for.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 20.0


async def test_an_idle_session_sleeps_and_an_input_wakes_it_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["state"], detail["compute"], detail["compute_cause"], detail["compute_detail"]) == (
        "idle",
        "asleep",
        "sleep",
        None,
    )

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    await event(api, session_id, "turn.ended", count=2)
    assert await final_text(api, session_id, 2) == "echo: two"
    names = [frame["event"] for frame in await events(api, session_id)]
    assert names.count("session.woke") == 1
    woke = names.index("session.woke")
    assert names.index("session.asleep") < woke < names.index("turn.started", woke)
    await close(api, session_id)


async def test_a_session_past_its_lifetime_expires_asleep_serves_reads_and_closes_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    expired = await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    assert expired["data"]["cause"] == "lifetime"
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["state"], detail["compute"]) == ("expired", "asleep")
    (listed,) = [row for row in (await api.get("/api/sessions"))["items"] if row["id"] == session_id]
    assert (listed["state"], listed["compute"]) == ("expired", "asleep")

    built = await api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md")
    assert built.content == b"Answer in one line."
    put = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/late.txt", content=b"late")
    prefix = f"session {session_id} expired at "
    assert put.status_code == 409
    assert put.json()["error"].startswith(prefix)
    assert datetime.fromisoformat(put.json()["error"][len(prefix) :]) == datetime.fromisoformat(detail["expires_at"])
    moved = await api.request_raw("POST", f"/api/sessions/{session_id}/agent-version", json={})
    assert (moved.status_code, moved.json()["error"]) == (409, put.json()["error"])

    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    names = [frame["event"] for frame in await events(api, session_id)]
    assert names.count("session.expired") == 1
    assert names[-1] == "session.closed"
