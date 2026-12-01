"""The kind's declarations a session reads when it calls them: the engine hosts at the open's route and at the
holder's read, and the state lifetime that bounds the session's deadline, read at the open.

The kinds are fake kinds declaring each answer (``tai42_e2e_kinds.declaring_kinds``); the expiry cases
run on the clock stack, whose sessions live ``SESSIONS_CLOCK_LIFETIME_SECONDS``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.session_driving import close, event, events, opened, person, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import (
    HOSTLESS_KIND,
    LATE_HOSTS_KIND,
    LONG_STATE_KIND,
    SHORT_STATE_KIND,
    SHORT_STATE_SECONDS,
    ZERO_STATE_KIND,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long an expiry the clock stack's walk writes is waited for.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 20.0


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


async def test_a_kind_whose_engine_hosts_raise_is_refused_at_the_open_s_route(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=HOSTLESS_KIND)
    refused = await api.request_raw("POST", "/api/sessions", json={"agent": agent})
    assert (refused.status_code, refused.json()["error"]) == (
        503,
        f"agent kind {HOSTLESS_KIND} declares no valid engine hosts: the engine's hosts are unknown",
    )


async def test_engine_hosts_that_raise_at_the_holder_s_read_fail_the_open_create_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=LATE_HOSTS_KIND)
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    message = f"agent kind {LATE_HOSTS_KIND} declares no valid engine hosts: the engine's hosts went away"
    waiting = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/x.txt", content=b"x")
    assert (waiting.status_code, waiting.json()["error"]) == (409, f"session {session_id} failed to open: {message}")
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "create_refused", "message": message}
    detail = await state(api, session_id, "failed")
    assert (detail["sandbox_session_id"], detail["compute"]) == (None, "none")
    assert "session.opened" not in [frame["event"] for frame in await events(api, session_id)]
    await close(api, session_id)


async def test_a_kind_declaring_a_zero_state_lifetime_is_refused_at_the_open(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=ZERO_STATE_KIND)
    refused = await api.request_raw("POST", "/api/sessions", json={"agent": agent})
    assert (refused.status_code, refused.json()["error"]) == (
        503,
        f"agent kind {ZERO_STATE_KIND} declares no valid state lifetime: 0",
    )


async def test_a_kind_declaring_no_state_lifetime_leaves_the_deadline_the_limit_s(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["kind_state_until"], detail["expiry_cause"]) == (None, "lifetime")
    await close(api, session_id)


async def test_a_state_lifetime_shorter_than_the_limit_expires_the_session_at_it(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind=SHORT_STATE_KIND))
    detail = await api.get(f"/api/sessions/{session_id}")
    until = _at(detail["kind_state_until"])
    assert until == _at(detail["opened_at"]) + timedelta(seconds=SHORT_STATE_SECONDS)
    assert (_at(detail["expires_at"]), detail["expiry_cause"]) == (until, "kind_state")

    expired = await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    assert expired["data"]["cause"] == "kind_state"
    late = await api.request_raw("POST", f"/api/sessions/{session_id}/input", json={"text": "late"})
    assert late.status_code == 409
    assert late.json()["error"].startswith(f"session {session_id} expired at ")
    assert (await api.get(f"/api/sessions/{session_id}"))["state"] == "expired"
    refused = await api.request_raw("POST", f"/api/sessions/{session_id}/fork", json={})
    assert refused.status_code == 409
    prefix = f"session {session_id} cannot be forked: its kind's state of it ended at "
    assert refused.json()["error"].startswith(prefix)
    assert _at(refused.json()["error"][len(prefix) :]) == until
    assert "turn.started" not in [frame["event"] for frame in await events(api, session_id)]
    await close(api, session_id)


async def test_a_state_lifetime_longer_than_the_limit_leaves_the_limit_s_deadline_and_the_fork(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind=LONG_STATE_KIND))
    detail = await api.get(f"/api/sessions/{session_id}")
    assert _at(detail["expires_at"]) == _at(detail["opened_at"]) + timedelta(seconds=SESSIONS_CLOCK_LIFETIME_SECONDS)
    assert detail["expiry_cause"] == "lifetime"
    assert _at(detail["kind_state_until"]) > _at(detail["expires_at"])

    expired = await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    assert expired["data"]["cause"] == "lifetime"
    forked = await api.post(f"/api/sessions/{session_id}/fork", json={})
    await event(api, forked["id"], "session.opened")
    await close(api, forked["id"])
    await close(api, session_id)
