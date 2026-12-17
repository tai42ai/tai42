"""The files door on a session whose end meets its act: a put whose wake lands past the deadline is refused with the
expired text at its second read; a ``wake`` read after a close is not applied (``wake_refused``) and the get that wrote
it answers the closed text from the log; a transfer the expiry ends fails ``503``; and an expired ``keep_running``
session is listed ``expired``, woken for a read with no engine and slept again by the idle rule, ``expired`` still
where that wake fails.

The sets run on the clock stack, whose sessions sleep and expire within seconds. The fake provider holds a create or a
read until the test releases it (``tai42_e2e.session_holds``), so the end lands while the act waits.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS, SESSIONS_CLOCK_LIFETIME_SECONDS
from tai42_e2e.session_driving import (
    close,
    engine_acts,
    event,
    event_names,
    file_put,
    listed_row,
    opened,
    person,
    state,
    switch_image,
    template,
    wakes_written,
)
from tai42_e2e.session_holds import (
    held_create_image,
    held_read_image,
    release_held_act,
    wait_for_held_act,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.sandbox_switches import HELD_TRANSFER_FILE

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "files")

#: How long the clock stack's expiry is waited for.
EXPIRY_DEADLINE = SESSIONS_CLOCK_LIFETIME_SECONDS + 30.0

#: How long the walk's sleep of an idle session is waited for.
SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 30.0


async def test_a_put_whose_wake_lands_past_the_deadline_is_refused_with_the_expired_text(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image, tag = held_create_image(uniq, after=1)
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    putting = asyncio.ensure_future(
        api.request_raw("PUT", f"/api/sessions/{session_id}/files/late.txt", content=b"late")
    )
    await asyncio.to_thread(wait_for_held_act, sessions_clock_stack, tag)
    await state(api, session_id, "expired", deadline=EXPIRY_DEADLINE)
    release_held_act(sessions_clock_stack, tag)

    put = await putting
    assert put.status_code == 409, put.text
    assert put.json()["error"].startswith(f"session {session_id} expired at ")
    await event(api, session_id, "session.expired")
    names = await event_names(api, session_id)
    assert names.index("session.woke") < names.index("session.expired")
    await close(api, session_id)


@pytest.mark.needs("store:postgres")
async def test_a_wake_read_after_a_close_is_not_applied_and_its_get_answers_the_closed_text(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image, tag = held_create_image(uniq, after=1)
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    # The input route waits on the holder for its answer, so it is sent beside the hold and read after it.
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "before the close"}))
    await asyncio.to_thread(wait_for_held_act, sessions_clock_stack, tag)
    getting = asyncio.ensure_future(api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md"))
    await wakes_written(sessions_clock_stack, session_id)
    await api.post(f"/api/sessions/{session_id}/close", json={})
    release_held_act(sessions_clock_stack, tag)

    got = await getting
    assert (got.status_code, got.json()["error"]) == (409, f"session {session_id} is closed")
    assert (await sending)["input_id"]
    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]) == (
        0,
        {"code": "wake_refused", "message": f"session {session_id} is closed"},
    )
    names = await event_names(api, session_id)
    # The input's wake alone created a compute: none is created on the closed session's key.
    assert names.count("session.woke") == 1
    assert names.index("turn.ended") < names.index("session.closed") < names.index("error")


async def test_a_transfer_the_expiry_ends_fails_with_503(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image, tag = held_read_image(uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await file_put(api, session_id, HELD_TRANSFER_FILE, b"held")
    getting = asyncio.ensure_future(api.request_raw("GET", f"/api/sessions/{session_id}/files/{HELD_TRANSFER_FILE}"))
    await asyncio.to_thread(wait_for_held_act, sessions_clock_stack, tag)
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    release_held_act(sessions_clock_stack, tag)

    got = await getting
    assert got.status_code == 503, got.text
    assert got.json()["error"].startswith("the transfer was interrupted: ")
    await close(api, session_id)


async def test_an_expired_keep_running_session_is_woken_for_a_read_with_no_engine_and_slept_again(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    agent = await template(api, uniq, keep_running=True, kind_settings={"record_engine_acts": True})
    session_id = await opened(api, agent)
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)
    listed = await listed_row(api, session_id)
    assert (listed["state"], listed["compute"]) == ("expired", "asleep")

    acts = await engine_acts(api, session_id)
    # The engine started at the open and never again: the wake of an expired session brings up no engine.
    assert acts.count("start") == 1
    # Slept before the expiry by the idle rule, then again after the read's wake.
    await event(api, session_id, "session.asleep", count=2, deadline=SLEEP_DEADLINE)
    names = await event_names(api, session_id)
    slept = [index for index, name in enumerate(names) if name == "session.asleep"]
    assert names.index("session.expired") < names.index("session.woke") < slept[1]
    assert "session.failed" not in names
    assert (await api.get(f"/api/sessions/{session_id}"))["state"] == "expired"
    await close(api, session_id)


async def test_an_expired_keep_running_session_whose_wake_fails_stays_expired_with_the_error_alone(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image = switch_image(uniq, "create-failed-after-1")
    agent = await template(api, uniq, keep_running=True, kind_settings={"image": image})
    session_id = await opened(api, agent)
    await event(api, session_id, "session.expired", deadline=EXPIRY_DEADLINE)

    got = await api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md")
    assert got.status_code == 409, got.text
    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]["code"]) == (0, "wake_failed")
    assert got.json()["error"] == f"session {session_id} failed to wake: {refused['data']['message']}"
    assert "session.failed" not in await event_names(api, session_id)
    assert (await api.get(f"/api/sessions/{session_id}"))["state"] == "expired"
    await close(api, session_id)
