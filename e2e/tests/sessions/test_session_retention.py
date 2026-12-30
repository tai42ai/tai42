"""The retention: an ended session removed by the walk once its ``removal_at`` passed, the kind's ``remove`` called once
per session — at the close, or at the removal of an expired session nobody closed. ``removal_at`` is written at the
end, past the template's own retention where it sets one, and moved to the close's by the owner's close of an expired
session, never by a change of the retention setting after it; an expired session is not removed under a files act in
flight, a ``remove`` written behind a files act's ``wake`` is executed after it, and a removed session's files door
answers ``404``. Its inputs' media goes with it: served while the session is kept, reclaimed by the media reaper after
its removal.

The once-removing kind raises at every call of ``remove`` after its first for a session, so a second
call leaves the session in place with ``remove_failed``; the removing kind raises at its first call
and succeeds after. The stack keeps an ended session ``SESSIONS_SHORT_RETENTION_SECONDS``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_LIFETIME_SECONDS, SESSIONS_SHORT_RETENTION_SECONDS
from tai42_e2e.media_uploads import media_upload
from tai42_e2e.session_files import file_put, session_file
from tai42_e2e.session_holds import held_create_image, release_held_act, wait_for_held_act
from tai42_e2e.session_log import event, event_names
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import opened, person, switch_image, template
from tai42_e2e.session_store import written_commands
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.sandbox_switches import HELD_TRANSFER_FILE
from tai42_e2e_kinds.names import FAKE_KIND, ONCE_REMOVING_KIND, REMOVING_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long an expiry is waited for: the session's lifetime and a walk.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 30.0

#: How long a removal is waited for once the session ended: the retention and a few walks.
REMOVAL_DEADLINE = SESSIONS_SHORT_RETENTION_SECONDS + 30.0

#: The retention setting's name, and a value no case outlives.
RETENTION_SETTING = "TAI_SESSIONS_RETENTION_SECONDS"
LONG_RETENTION_SECONDS = 3600


async def _removed(api: ApiClient, session_id: str) -> None:
    """Wait until the session's get answers ``404``."""

    async def gone() -> bool | None:
        answered = await api.request_raw("GET", f"/api/sessions/{session_id}")
        return True if answered.status_code == 404 else None

    await wait_for_async(gone, deadline=REMOVAL_DEADLINE, message=f"session {session_id} was never removed")


async def _served_status(stack: TaiStack, media_id: str) -> int:
    """The served-media route's status for ``media_id``; the id is the capability, so no key is carried."""
    return (await ApiClient(stack.base_url()).request_raw("GET", f"/api/interactions/media/{media_id}")).status_code


def _retained(ended_at: str, removal_at: str) -> timedelta:
    return datetime.fromisoformat(removal_at) - datetime.fromisoformat(ended_at)


@pytest.mark.parametrize("kind", [FAKE_KIND, ONCE_REMOVING_KIND])
async def test_a_closed_session_is_removed_past_its_removal_at_with_no_second_remove(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str], kind: str
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind=kind))
    assert (await api.get(f"/api/sessions/{session_id}"))["removal_at"] is None
    await api.post(f"/api/sessions/{session_id}/close", json={})
    detail = await state(api, session_id, "closed")
    assert _retained(detail["closed_at"], detail["removal_at"]) == timedelta(seconds=SESSIONS_SHORT_RETENTION_SECONDS)
    assert "error" not in await event_names(api, session_id)
    await _removed(api, session_id)
    assert await refusal_of(api, "GET", f"/api/sessions/{session_id}/files/AGENTS.md") == (
        404,
        f"session {session_id} is not yours or does not exist",
    )


async def test_a_template_s_own_retention_wins_over_the_deployment_s_at_the_expiry_and_at_the_close(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq, retention_seconds=LONG_RETENTION_SECONDS))
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    expired = await api.get(f"/api/sessions/{session_id}")
    assert _retained(expired["expires_at"], expired["removal_at"]) == timedelta(seconds=LONG_RETENTION_SECONDS)
    await api.post(f"/api/sessions/{session_id}/close", json={})
    closed = await state(api, session_id, "closed")
    assert _retained(closed["closed_at"], closed["removal_at"]) == timedelta(seconds=LONG_RETENTION_SECONDS)


async def test_the_owner_s_close_of_an_expired_session_moves_its_removal_at_to_the_close_s(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    expired = await api.get(f"/api/sessions/{session_id}")
    assert _retained(expired["expires_at"], expired["removal_at"]) == timedelta(
        seconds=SESSIONS_SHORT_RETENTION_SECONDS
    )
    await api.post(f"/api/sessions/{session_id}/close", json={})
    closed = await state(api, session_id, "closed")
    assert _retained(closed["closed_at"], closed["removal_at"]) == timedelta(seconds=SESSIONS_SHORT_RETENTION_SECONDS)
    assert datetime.fromisoformat(closed["removal_at"]) > datetime.fromisoformat(expired["removal_at"])
    await _removed(api, session_id)


async def test_an_expired_session_nobody_closed_is_removed_with_one_remove(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind=ONCE_REMOVING_KIND))
    # ``removal_at`` is written with ``session.expired``; the deadline alone reads the session expired before it.
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    detail = await api.get(f"/api/sessions/{session_id}")
    assert _retained(detail["expires_at"], detail["removal_at"]) == timedelta(seconds=SESSIONS_SHORT_RETENTION_SECONDS)
    assert "error" not in await event_names(api, session_id)
    await _removed(api, session_id)


async def test_a_remove_that_raises_at_the_retention_keeps_the_session_until_a_walk_removes_it(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind=REMOVING_KIND))
    await state(api, session_id, "expired", deadline=EXPIRY_DEADLINE)
    failed = await event(api, session_id, "error", deadline=REMOVAL_DEADLINE)
    assert failed["turn"] == 0
    assert failed["data"] == {"code": "remove_failed", "message": f"the engine kept its state of {session_id}"}
    await _removed(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_change_of_the_retention_setting_after_the_end_moves_no_removal_at(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    sessions_retention_stack.restart_with_env({RETENTION_SETTING: str(LONG_RETENTION_SECONDS)})
    try:
        # Removed on the walk past the ``removal_at`` the close wrote, not an hour after the close.
        await _removed(api, session_id)
    finally:
        sessions_retention_stack.restart_with_env({RETENTION_SETTING: str(SESSIONS_SHORT_RETENTION_SECONDS)})


async def test_an_expired_session_is_not_removed_under_a_files_act_in_flight_and_is_removed_after_it(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    image = switch_image(uniq, "get-held")
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await file_put(api, session_id, HELD_TRANSFER_FILE, b"held")
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    expired = await api.get(f"/api/sessions/{session_id}")

    # The read is held open past ``removal_at``: the walks' ``remove`` waits for it.
    assert await session_file(api, session_id, HELD_TRANSFER_FILE) == b"held"
    assert datetime.now(UTC) > datetime.fromisoformat(expired["removal_at"])
    still = await api.request_raw("GET", f"/api/sessions/{session_id}")
    assert still.status_code == 200, still.text
    await _removed(api, session_id)


@pytest.mark.needs("files", "store:postgres")
async def test_a_remove_written_behind_a_files_act_s_wake_is_executed_after_it(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    image, tag = held_create_image(uniq, after=1)
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    # The get's wake is held at its create while the walk writes the remove behind it.
    getting = asyncio.ensure_future(api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md"))
    await asyncio.to_thread(wait_for_held_act, sessions_retention_stack, tag)

    async def remove_written() -> bool:
        return "remove" in written_commands(sessions_retention_stack, session_id)

    await wait_for_async(remove_written, deadline=REMOVAL_DEADLINE, message="the walk never wrote the remove")
    commands = written_commands(sessions_retention_stack, session_id)
    assert commands.index("wake") < commands.index("remove"), commands
    release_held_act(sessions_retention_stack, tag)

    got = await getting
    assert (got.status_code, got.content) == (200, b"Answer in one line.")
    await _removed(api, session_id)


async def test_a_removed_session_s_inputs_media_is_reclaimed_after_its_removal(
    sessions_retention_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_retention_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    body, headers = media_upload("notes.txt", "text/plain", b"notes kept as long as the session\n")
    media_id = (await api.request_raw("POST", "/api/media", content=body, headers=headers)).json()["data"]["media_id"]
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "read", "attachments": [media_id]})
    await event(api, session_id, "turn.ended")
    assert await _served_status(sessions_retention_stack, media_id) == 200

    await api.post(f"/api/sessions/{session_id}/close", json={})
    await state(api, session_id, "closed")
    assert await _served_status(sessions_retention_stack, media_id) == 200
    await _removed(api, session_id)

    async def reclaimed() -> bool | None:
        return True if await _served_status(sessions_retention_stack, media_id) == 404 else None

    await wait_for_async(reclaimed, deadline=REMOVAL_DEADLINE, message=f"media {media_id} outlived its session")
