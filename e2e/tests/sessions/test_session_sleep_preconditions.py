"""A ``sleep`` the walk wrote on an idle session runs only where the one idle definition holds when the holder takes
it: an input written behind it, or a files act whose clock write lands before it, leaves it unexecuted, and the
compute is slept by a later walk's ``sleep`` alone.

The walk writes the ``sleep`` and takes the session over; the fake kind holds that take-over's ``attach`` until the
test releases it, so the act is written between the ``sleep``'s write and its execution, read from the stack's store.
The sets run on the clock stack, where an idle session is slept within seconds of its last act.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS
from tai42_e2e.session_driving import close, event, events, final_text, opened, person, template, written_commands
from tai42_e2e.session_holds import held_call_script, release_held_call, wait_for_held_call
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "store:postgres")

#: How long the walk's sleep of an idle session is waited for.
SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 30.0


async def _sleep_written_and_held(
    stack: TaiStack, uniq: Callable[[str], str], signal_dir: Path
) -> tuple[ApiClient, str]:
    """A session left idle until the walk wrote its ``sleep``, its holder held in the take-over's ``attach``."""
    api = person(stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings=held_call_script(signal_dir, "attach")))
    wait_for_held_call(signal_dir, "attach")
    assert written_commands(stack, session_id) == ["open", "sleep"]
    return api, session_id


async def test_a_sleep_written_before_an_input_is_not_executed_after_it(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, session_id = await _sleep_written_and_held(sessions_clock_stack, uniq, tmp_path)
    # The input route waits on the holder for its answer, so it is sent beside the hold and read after it.
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "behind the sleep"}))

    async def input_written() -> bool:
        return written_commands(sessions_clock_stack, session_id)[-1:] == ["input"]

    await wait_for_async(input_written, deadline=30.0, message="the input was never written")
    release_held_call(tmp_path)
    assert (await sending)["input_id"]

    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, 1) == "echo: behind the sleep"
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    names = [frame["event"] for frame in await events(api, session_id)]
    assert names.count("session.asleep") == 1
    assert names.index("turn.ended") < names.index("session.asleep")
    # The first sleep met the queued input and was not executed; a later walk's sleep slept the compute.
    assert written_commands(sessions_clock_stack, session_id) == ["open", "sleep", "input", "sleep"]
    await close(api, session_id)


async def test_a_get_on_a_running_compute_at_the_idle_boundary_is_never_slept_under(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, session_id = await _sleep_written_and_held(sessions_clock_stack, uniq, tmp_path)
    got = await api.request_raw("GET", f"/api/sessions/{session_id}/files/AGENTS.md")
    assert (got.status_code, got.content) == (200, b"Answer in one line.")
    release_held_call(tmp_path)

    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    names = [frame["event"] for frame in await events(api, session_id)]
    assert (names.count("session.asleep"), "session.woke" in names) == (1, False)
    # The get's clock write reached the first sleep's idle read, which left it unexecuted.
    assert written_commands(sessions_clock_stack, session_id) == ["open", "sleep", "sleep"]
    await close(api, session_id)
