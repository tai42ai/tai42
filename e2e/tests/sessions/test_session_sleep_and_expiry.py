"""The clock's acts on a session: the idle sleep and the wake an input makes, and the expiry at the lifetime limit.

The sets run on the clock stack: a session sleeps ``SESSIONS_CLOCK_IDLE_SECONDS`` after its last act and expires
``SESSIONS_CLOCK_LIFETIME_SECONDS`` after its open.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import event, event_names, input_reply
from tai42_e2e.session_rows import listed_row, state
from tai42_e2e.session_setup import close, opened, person, template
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

    assert await input_reply(api, session_id, "two") == "echo: two"
    names = await event_names(api, session_id)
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
    listed = await listed_row(api, session_id)
    assert (listed["state"], listed["compute"]) == ("expired", "asleep")

    assert await session_file(api, session_id, "AGENTS.md") == b"Answer in one line."
    status, error = await refusal_of(api, "PUT", f"/api/sessions/{session_id}/files/late.txt", content=b"late")
    prefix = f"session {session_id} expired at "
    assert status == 409
    assert error.startswith(prefix)
    assert datetime.fromisoformat(error[len(prefix) :]) == datetime.fromisoformat(detail["expires_at"])
    assert await refusal_of(api, "POST", f"/api/sessions/{session_id}/agent-version", json={}) == (409, error)

    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    names = await event_names(api, session_id)
    assert names.count("session.expired") == 1
    assert names[-1] == "session.closed"
