"""The engine's lifetime between turns: without ``keep_running`` it is shut at each turn's end and started before the
next, with it it stays up from the open; the kind's credentials are placed before every turn either way.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import SESSION_DEADLINE, close, event, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine_state import ENGINE_ACTS_FILE

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def _acts_after_two_turns(api: ApiClient, session_id: str, count: int) -> list[str]:
    """The engine's acts once two turns ended and ``count`` acts are written."""
    for turn, text in enumerate(("one", "two"), start=1):
        await api.post(f"/api/sessions/{session_id}/input", json={"text": text})
        await event(api, session_id, "turn.ended", count=turn)

    async def written() -> list[str] | None:
        acts = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ENGINE_ACTS_FILE}")
        listed = acts.content.decode().split() if acts.status_code == 200 else []
        return listed if len(listed) >= count else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message="the engine's acts were never written")


async def test_an_engine_without_keep_running_is_shut_at_each_turn_s_end_and_started_before_the_next(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"record_engine_acts": True}))
    acts = await _acts_after_two_turns(api, session_id, 6)
    assert acts == ["start", "place", "shutdown", "start", "place", "shutdown"]
    await close(api, session_id)


async def test_an_engine_with_keep_running_stays_up_from_the_open_with_credentials_placed_before_each_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, keep_running=True, kind_settings={"record_engine_acts": True})
    session_id = await opened(api, agent)
    assert await _acts_after_two_turns(api, session_id, 3) == ["start", "place", "place"]
    await close(api, session_id)
