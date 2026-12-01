"""The template version a session runs: the pinned version's document on every turn until a version move, read again
after a take-over, and the build that follows ``built_version`` — run again at the next wake where a move's build
failed, handed the version the workspace was built from.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import (
    TAKE_OVER_DEADLINE,
    close,
    event,
    final_text,
    lose_the_holder,
    opened,
    person,
    state,
    template,
)
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The scripted engine answering each turn with the template version it runs and its instructions.
REPORTING = {"report_template": True}


async def _file(api: ApiClient, session_id: str, path: str) -> bytes:
    return (await api.request_raw("GET", f"/api/sessions/{session_id}/files/{path}")).content


async def _answer(api: ApiClient, session_id: str, turn: int) -> str:
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "which"})
    await event(api, session_id, "turn.ended", count=turn, deadline=TAKE_OVER_DEADLINE)
    return await final_text(api, session_id, turn)


async def test_a_move_s_failed_build_runs_again_at_the_next_wake_from_the_built_version(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    session_id = await opened(api, agent)
    assert (await api.get(f"/api/sessions/{session_id}"))["built_version"] == 1
    assert await _file(api, session_id, ".previous-build") == b"none"

    script = {"fail_at": "build", "fail_calls": [1], "fail_text": "the build broke"}
    await api.post(
        f"/api/agents/{agent}/versions", json={"kind": "e2e-fake-kind", "instructions": "v2", "kind_settings": script}
    )
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "wake_failed", "message": "the build broke"}
    detail = await state(api, session_id, "failed")
    assert (detail["agent_version"], detail["built_version"]) == (2, 1)

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})
    await event(api, session_id, "turn.ended")
    assert (await api.get(f"/api/sessions/{session_id}"))["built_version"] == 2
    assert await _file(api, session_id, "AGENTS.md") == b"v2"
    assert await _file(api, session_id, ".previous-build") == b"1"
    await close(api, session_id)


async def test_a_turn_reads_the_pinned_version_until_a_move_and_the_new_one_after(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind_settings=REPORTING)
    session_id = await opened(api, agent)
    await api.post(
        f"/api/agents/{agent}/versions",
        json={"kind": "e2e-fake-kind", "instructions": "v2", "kind_settings": REPORTING},
    )
    assert await _answer(api, session_id, 1) == "1: Answer in one line."
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    assert await _answer(api, session_id, 2) == "2: v2"
    await close(api, session_id)


async def test_a_turn_after_a_take_over_reads_the_pinned_version(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    agent = await template(api, uniq, kind_settings=REPORTING)
    session_id = await opened(api, agent)
    assert await _answer(api, session_id, 1) == "1: Answer in one line."
    await api.post(
        f"/api/agents/{agent}/versions",
        json={"kind": "e2e-fake-kind", "instructions": "v2", "kind_settings": REPORTING},
    )
    lose_the_holder(sessions_takeover_stack)
    assert await _answer(api, session_id, 2) == "1: Answer in one line."
    await close(api, session_id)
