"""The engine's shutdown reporting a failure, or raising: on a session that goes on, the session fails
``shutdown_failed`` with its compute ended and its disks kept, and the next input wakes it; at the close and at the
expire, the end proceeds, the failure written as ``kind.shutdown_failed`` before it and told to the owner in one
notification, which a later failed shutdown of the ended session tells again under the same id.

The fake kind's script fails the shutdown at every call, or at the calls it numbers per session; it can end its
worker inside a shutdown, so the next holder runs the end again, which calls the shutdown again.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.session_driving import (
    TAKE_OVER_DEADLINE,
    account,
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
from tai42_e2e_kinds.names import REMOVING_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The text the fake kind's failed shutdown reports.
FAILURE = "the engine did not stop"

#: How long the walk's sleep of an idle session is waited for.
SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 15.0

#: How long the clock stack's expiry is waited for.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 20.0


def _failing_once() -> dict[str, Any]:
    return {"fail_at": "shutdown", "fail_calls": [1], "fail_text": FAILURE}


async def _fails_then_runs_the_next_input(api: ApiClient, session_id: str) -> None:
    """The session failed ``shutdown_failed`` with its compute ended; the next input wakes it on its kept disks."""
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "shutdown_failed", "message": FAILURE}
    assert (await state(api, session_id, "failed"))["compute"] == "none"
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "again"})
    started = await event(api, session_id, "turn.started", count=await _turns(api, session_id) + 1)
    await event(api, session_id, "turn.ended", count=started["turn"])
    assert await final_text(api, session_id, started["turn"]) == "echo: again"
    kept = await api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md")
    assert kept.content == b"Answer in one line."


async def _told(api: ApiClient, session_id: str) -> list[str]:
    """The owner's notifications about the session."""
    feed = (await api.get("/api/notifications"))["notifications"]
    return [record["message"] for record in feed if session_id in record["message"]]


async def _turns(api: ApiClient, session_id: str) -> int:
    return [frame["event"] for frame in await events(api, session_id)].count("turn.started")


async def test_a_shutdown_failing_at_a_turn_s_end_fails_the_session_and_the_next_input_wakes_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings=_failing_once()))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await _fails_then_runs_the_next_input(api, session_id)
    await close(api, session_id)


async def test_a_shutdown_failing_at_a_version_move_fails_the_session_with_the_move_unapplied(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, keep_running=True, kind_settings=_failing_once())
    session_id = await opened(api, agent)
    await api.post(
        f"/api/agents/{agent}/versions",
        json={"kind": "e2e-fake-kind", "instructions": "v2", "keep_running": True, "kind_settings": _failing_once()},
    )
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await _fails_then_runs_the_next_input(api, session_id)
    assert (await api.get(f"/api/sessions/{session_id}"))["agent_version"] == 1
    assert "session.agent_version" not in [frame["event"] for frame in await events(api, session_id)]
    await close(api, session_id)


@pytest.mark.needs("kind:accounts")
async def test_a_shutdown_failing_at_the_close_closes_the_session_and_tells_its_owner_once(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await account(sessions_stack, uniq)
    script = {"fail_at": "shutdown", "fail_text": FAILURE}
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    (failed,) = [frame for frame in logged if frame["event"] == "kind.shutdown_failed"]
    assert (failed["turn"], failed["data"]) == (0, {"cause": FAILURE})
    assert names.index("kind.shutdown_failed") < names.index("session.closed")
    assert "session.failed" not in names

    assert await _told(api, session_id) == [
        f"Your session {session_id} ({agent}) was closed; its engine's shutdown failed: {FAILURE}."
    ]


async def test_a_shutdown_failing_at_the_idle_sleep_fails_the_session_and_the_next_input_wakes_it(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=_failing_once()))
    failed = await event(api, session_id, "session.failed", deadline=SLEEP_DEADLINE)
    assert failed["data"]["code"] == "shutdown_failed"
    assert "session.asleep" not in [frame["event"] for frame in await events(api, session_id)]
    await _fails_then_runs_the_next_input(api, session_id)
    await close(api, session_id)


async def test_a_shutdown_that_raises_is_read_as_its_failure_with_the_raise_s_text(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {**_failing_once(), "shutdown_raises": True}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await _fails_then_runs_the_next_input(api, session_id)
    await close(api, session_id)


@pytest.mark.needs("kind:accounts")
async def test_a_shutdown_failing_at_the_expire_is_written_before_it_and_told_once_under_one_id(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await account(sessions_clock_stack, uniq)
    script = {"hold": True, "fail_at": "shutdown", "fail_text": FAILURE}
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")

    expired = await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    assert expired["data"]["cause"] == "lifetime"
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    (failed,) = [frame for frame in logged if frame["event"] == "kind.shutdown_failed"]
    assert (failed["turn"], failed["data"]) == (0, {"cause": FAILURE})
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    assert (await state(api, session_id, "expired"))["compute"] == "asleep"
    ended = (
        f"Your session {session_id} ({agent}) has ended; its engine's shutdown failed: {FAILURE}. "
        "Its disks are kept as they are until "
    )
    (told,) = await _told(api, session_id)
    assert (told.startswith(ended), told.endswith(", or until you close it.")) == (True, True)

    kept = await api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md")
    assert kept.content == b"Answer in one line."
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    names = [frame["event"] for frame in await events(api, session_id)]
    assert (names.count("kind.shutdown_failed"), names.count("session.expired")) == (2, 1)
    assert names.index("session.expired") < names.index("session.asleep")
    (again,) = await _told(api, session_id)
    assert again.startswith(ended)
    await close(api, session_id)


async def test_a_sleep_whose_holder_was_lost_in_its_failed_shutdown_is_run_again_to_failed_never_asleep(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    script = {"fail_at": "shutdown", "fail_text": FAILURE, "lose_worker_at": "shutdown"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    respawn_after_the_engine_ended_it(sessions_clock_stack)
    failed = await event(api, session_id, "session.failed", deadline=TAKE_OVER_DEADLINE + SLEEP_DEADLINE)
    assert failed["data"] == {"code": "shutdown_failed", "message": FAILURE}
    names = [frame["event"] for frame in await events(api, session_id)]
    assert (names.count("session.failed"), "session.asleep" in names) == (1, False)
    assert (await state(api, session_id, "failed"))["compute"] == "none"
    await close(api, session_id)


@pytest.mark.needs("kind:accounts")
async def test_a_close_whose_remove_raised_after_a_failed_shutdown_is_completed_by_the_walk_telling_the_owner_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, api = await account(sessions_clock_stack, uniq)
    agent = await template(api, uniq, kind=REMOVING_KIND, keep_running=True, kind_settings=_failing_once())
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/close", json={})
    failed = await event(api, session_id, "error")
    assert failed["data"] == {"code": "close_failed", "message": f"the engine kept its state of {session_id}"}
    await event(api, session_id, "session.closed")
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("kind.shutdown_failed"), names.count("error"), names.count("session.closed")) == (1, 1, 1)
    assert names.index("kind.shutdown_failed") < names.index("error") < names.index("session.closed")
    assert await _told(api, session_id) == [
        f"Your session {session_id} ({agent}) was closed; its engine's shutdown failed: {FAILURE}."
    ]
