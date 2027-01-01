"""The template version a session runs: the pinned version's document on every turn until a version move, read again
after a take-over, and the build that follows ``built_version`` and ``started_builds`` — after a move whose build
failed part-way, handed the built version's document then the failed build's, at the next wake, at a move to a third
version and at a move back to the version before.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, lose_the_holder
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import event, input_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The scripted engine answering each turn with the template version it runs and its instructions.
REPORTING = {"report_template": True}


async def _v2_failed_part_way(api: ApiClient, uniq: Callable[[str], str]) -> tuple[str, str]:
    """A session opened on v1, its open's build handed no document, whose move to v2 failed in its build; the
    template's name and the session's id."""
    agent = await template(api, uniq)
    session_id = await opened(api, agent)
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["built_version"], detail["started_builds"]) == (1, [])
    assert await session_file(api, session_id, ".previous-build") == b"none"

    script = {"fail_at": "build", "fail_calls": [1], "fail_text": "the build broke"}
    await api.post(
        f"/api/agents/{agent}/versions", json={"kind": "e2e-fake-kind", "instructions": "v2", "kind_settings": script}
    )
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "wake_failed", "message": "the build broke"}
    detail = await state(api, session_id, "failed")
    assert (detail["agent_version"], detail["built_version"], detail["started_builds"]) == (2, 1, [2])
    return agent, session_id


async def _built(api: ApiClient, session_id: str, version: int, instructions: bytes) -> None:
    """The session built at ``version``, handed v1's document then the failed v2's."""
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["agent_version"], detail["built_version"], detail["started_builds"]) == (version, version, [])
    assert await session_file(api, session_id, "AGENTS.md") == instructions
    assert await session_file(api, session_id, ".previous-build") == b"1,2"


async def test_a_move_s_failed_build_runs_again_at_the_next_wake_handed_the_built_and_the_failed_versions(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    _, session_id = await _v2_failed_part_way(api, uniq)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"})
    await event(api, session_id, "turn.ended")
    await _built(api, session_id, 2, b"v2")
    await close(api, session_id)


async def test_a_move_to_a_third_version_after_a_failed_build_is_handed_the_built_and_the_failed_versions(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent, session_id = await _v2_failed_part_way(api, uniq)
    await api.post(f"/api/agents/{agent}/versions", json={"kind": "e2e-fake-kind", "instructions": "v3"})
    await api.post(f"/api/sessions/{session_id}/agent-version", json={"version": 3})
    await event(api, session_id, "session.agent_version")
    await _built(api, session_id, 3, b"v3")
    await close(api, session_id)


async def test_a_move_back_to_the_built_version_after_a_failed_build_builds_it_again(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    _, session_id = await _v2_failed_part_way(api, uniq)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={"version": 1})
    await event(api, session_id, "session.agent_version")
    await _built(api, session_id, 1, b"Answer in one line.")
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
    assert await input_reply(api, session_id, "which", deadline=TAKE_OVER_DEADLINE) == "1: Answer in one line."
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    assert await input_reply(api, session_id, "which", deadline=TAKE_OVER_DEADLINE) == "2: v2"
    await close(api, session_id)


async def test_a_turn_after_a_take_over_reads_the_pinned_version(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    # The engine stays up between turns, so the session is held when its worker is lost.
    agent = await template(api, uniq, keep_running=True, kind_settings=REPORTING)
    session_id = await opened(api, agent)
    assert await input_reply(api, session_id, "which", deadline=TAKE_OVER_DEADLINE) == "1: Answer in one line."
    await api.post(
        f"/api/agents/{agent}/versions",
        json={"kind": "e2e-fake-kind", "instructions": "v2", "kind_settings": REPORTING},
    )
    await lose_the_holder(sessions_takeover_stack, session_id)
    assert await input_reply(api, session_id, "which", deadline=TAKE_OVER_DEADLINE) == "1: Answer in one line."
    await close(api, session_id)
