"""A command's precondition read again when the holder executes it: a version move written while the session was idle
is not applied over work an input ahead of it opened, nor on a session a close or the deadline ended before it ran,
and an input whose turn would start past the deadline is dropped at its ``turn.started``.

The fake kind holds the engine's ``start`` for the input's turn until the test releases it, so the move, the close and
the deadline are reached while the input is executed and before its turn starts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.session_driving import close, event, events, opened, person, state, template
from tai42_e2e.session_holds import held_call_script, release_held_call, wait_for_held_call
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long the clock stack's deadline is waited for.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 30.0


async def _held_before_its_turn(
    stack: TaiStack, uniq: Callable[[str], str], signal_dir: Path, **script: Any
) -> tuple[ApiClient, str, asyncio.Future[dict[str, Any]]]:
    """A session of a template with a second version, its input's execution held in the engine's ``start``; the
    client, the session and the input's pending answer."""
    api = person(stack, uniq)
    agent = await template(api, uniq, kind_settings=held_call_script(signal_dir, "start", **script))
    await api.post(f"/api/agents/{agent}/versions", json={"kind": FAKE_KIND, "instructions": "v2"})
    session_id = await opened(api, agent)
    # The input route waits on the holder for its answer, so it is sent beside the hold and read after it.
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "held"}))
    wait_for_held_call(signal_dir, "start")
    moved = await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    assert moved["agent_version"] == 1
    return api, session_id, sending


async def _move_refused(api: ApiClient, session_id: str) -> str:
    """The move left unapplied with its ``error`` at turn ``0``; the error's message."""
    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]["code"]) == (0, "agent_version_refused")
    names = [frame["event"] for frame in await events(api, session_id)]
    assert "session.agent_version" not in names
    assert (await api.get(f"/api/sessions/{session_id}"))["agent_version"] == 1
    return str(refused["data"]["message"])


async def test_a_version_move_written_while_idle_is_not_applied_over_work_opened_since(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, session_id, sending = await _held_before_its_turn(sessions_stack, uniq, tmp_path, background=True)
    release_held_call(tmp_path)
    await sending

    await event(api, session_id, "turn.ended")
    assert await _move_refused(api, session_id) == "the session has 1 open work items"
    detail = await api.get(f"/api/sessions/{session_id}")
    assert len(detail["open_work"]) == 1
    await close(api, session_id)


async def test_a_version_move_written_before_a_close_is_not_applied_at_the_holder(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, session_id, sending = await _held_before_its_turn(sessions_stack, uniq, tmp_path)
    await api.post(f"/api/sessions/{session_id}/close", json={})
    release_held_call(tmp_path)
    await sending

    await event(api, session_id, "session.closed")
    assert await _move_refused(api, session_id) == f"session {session_id} is closed"
    names = [frame["event"] for frame in await events(api, session_id)]
    assert names.index("turn.ended") < names.index("session.closed") < names.index("error")


async def test_an_input_whose_turn_would_start_past_the_deadline_is_dropped_and_a_move_behind_it_not_applied(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, session_id, sending = await _held_before_its_turn(sessions_clock_stack, uniq, tmp_path)
    expired = await state(api, session_id, "expired", deadline=EXPIRY_DEADLINE)
    release_held_call(tmp_path)
    assert (await sending)["turn"] is None

    dropped = await event(api, session_id, "input.dropped")
    assert (dropped["turn"], dropped["data"]["text"], dropped["data"]["cause"]) == (0, "held", "expired")
    await event(api, session_id, "session.expired")
    message = await _move_refused(api, session_id)
    prefix = f"session {session_id} expired at "
    assert message.startswith(prefix)
    assert datetime.fromisoformat(message[len(prefix) :]) == datetime.fromisoformat(expired["expires_at"])
    names = [frame["event"] for frame in await events(api, session_id)]
    assert "turn.started" not in names
    assert names.count("session.expired") == 1
    await close(api, session_id)
