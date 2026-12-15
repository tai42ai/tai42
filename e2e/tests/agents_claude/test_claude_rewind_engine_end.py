"""The engine of a ``claude_code`` session ending inside a rewind: read from what it left on the home, the rewind
refused with the text of where it stopped or reported done, and finished by a rewind again to the same turn; the
engine killed under a cut with the next prompt written; and a rewind's relay killed at the sandbox's output bound."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.session_driving import close, event, event_names, events_named, state
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.conversing_views import COMPACTED, acts_named, connects

from ._claude_conversation import (
    CHECKPOINTS,
    conversing,
    engine_died,
    kept_conversation,
    ran_to_end,
    recorded_rewind,
    rewind_refused,
    rewound,
    said,
)
from ._claude_support import ENGINE_SCRIPTS, engine_home, play

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: The cause of an engine's end that wrote no ``fatal``.
ENGINE_ENDED: Final = "the engine's process ended unexpectedly; the next turn starts it again"

#: The ``fatal`` of an engine whose restore of the files Claude Code never answered.
RESTORE_LOST: Final = "Exception: Control request timeout: rewind_files"

#: The refusal of a rewind to before turn 2 its engine's end left part done.
PENDING: Final = (
    "the engine ended during the rewind to turn 2; the files may be restored to its point already and the "
    "conversation is not cut: rewind again to finish it"
)

#: The relay's end at the sandbox's output bound.
RELAY_KILLED: Final = (
    "the relay's output passed the sandbox exec bound; set TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES under "
    "TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES"
)


async def _errors(api: ApiClient, session_id: str) -> list[tuple[int, dict[str, Any]]]:
    return [(frame["turn"], frame["data"]) for frame in await events_named(api, session_id, "error")]


async def _two_turns_then(stack: TaiStack, uniq: Callable[[str], str], script: str) -> tuple[ApiClient, str]:
    """A session that checkpoints its files, run for two turns, whose next engine plays ``script``."""
    api, session_id = await conversing(stack, uniq, kind_settings=CHECKPOINTS)
    await said(api, session_id, "one", "two")
    play(stack, ENGINE_SCRIPTS / script)
    return api, session_id


@pytest.mark.parametrize(
    ("script", "gone", "restores"),
    [
        ("dies_before_a_rewind.py", ENGINE_ENDED, 1),
        ("dies_restoring_files.py", ENGINE_ENDED, 2),
        ("dies_before_a_cut.py", ENGINE_ENDED, 1),
        ("loses_the_restore.py", RESTORE_LOST, 2),
    ],
)
async def test_a_rewind_its_engine_ended_in_is_refused_with_where_it_stopped_and_a_rewind_again_finishes_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], script: str, gone: str, restores: int
) -> None:
    stack = claude_agent_stack
    api, session_id = await _two_turns_then(stack, uniq, script)
    refusal = ENGINE_ENDED if script == "dies_before_a_rewind.py" else PENDING
    assert await rewind_refused(api, session_id, 2) == refusal
    assert await _errors(api, session_id) == [
        (0, {"code": "engine_gone", "message": gone}),
        (0, {"code": "rewind_refused", "message": refusal}),
    ]
    assert "session.rewound" not in await event_names(api, session_id)
    await state(api, session_id, "idle")

    play(stack, ENGINE_SCRIPTS / "converses.py")
    assert await rewound(api, session_id, 2) is True
    home = engine_home(stack, session_id)
    assert acts_named(home).count("rewind_files") == restores
    record = recorded_rewind(home)
    assert record is not None
    assert (record.turn, record.files_done) == (2, True)
    await close(api, session_id)


async def test_a_rewind_its_engine_ended_in_after_the_cut_is_reported_done(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await _two_turns_then(claude_agent_stack, uniq, "dies_after_a_cut.py")
    assert await rewound(api, session_id, 2) is True
    assert await _errors(api, session_id) == [(0, {"code": "engine_gone", "message": ENGINE_ENDED})]
    assert acts_named(engine_home(claude_agent_stack, session_id)).count("rewind_files") == 1
    await close(api, session_id)


async def test_a_rewind_left_pending_leaves_the_conversation_uncut_and_a_rewind_again_skips_the_files_done(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await _two_turns_then(stack, uniq, "dies_before_a_cut.py")
    assert await rewind_refused(api, session_id, 2) == PENDING
    play(stack, ENGINE_SCRIPTS / "converses.py")
    await said(api, session_id, "three")
    home = engine_home(stack, session_id)
    assert connects(home)[-1] == {"resume": kept_conversation(home), "resume_session_at": None}
    assert await rewound(api, session_id, 2) is True
    assert acts_named(home).count("rewind_files") == 1
    await close(api, session_id)


async def test_a_rewind_left_pending_with_a_compaction_since_is_refused_again_and_its_record_is_gone(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await _two_turns_then(stack, uniq, "compacts_and_dies_in_a_rewind.py")
    assert await rewind_refused(api, session_id, 2) == PENDING
    play(stack, ENGINE_SCRIPTS / "converses.py")
    assert await rewind_refused(api, session_id, 2, count=2) == COMPACTED.format(2)
    assert recorded_rewind(engine_home(stack, session_id)) is None
    await close(api, session_id)


async def test_a_prompt_written_under_a_cut_before_the_engine_was_killed_is_the_conversation_s_after(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq)
    await said(api, session_id, "one", "two")
    assert await rewound(api, session_id, 2) is False
    play(stack, ENGINE_SCRIPTS / "dies_after_the_prompt.py")
    await ran_to_end(api, session_id, "three")
    await engine_died(api, session_id)
    play(stack, ENGINE_SCRIPTS / "converses.py")
    await said(api, session_id, "four")
    home = engine_home(stack, session_id)
    assert [connect["resume_session_at"] is None for connect in connects(home)[-2:]] == [False, True]
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_rewind_whose_relay_passed_the_sandbox_s_bound_fails_the_session_and_a_rewind_again_makes_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    with deployment_settings(stack, {"TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES": str(4 * 1024 * 1024)}):
        api, session_id = await conversing(stack, uniq, "floods_a_rewinds_relay.py")
        await said(api, session_id, "one")
        await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
        failed = await event(api, session_id, "session.failed")
        assert failed["data"] == {"code": "relay_killed", "message": RELAY_KILLED}
        assert "session.rewound" not in await event_names(api, session_id)

        play(stack, ENGINE_SCRIPTS / "converses.py")
        assert await rewound(api, session_id, 1) is False
        await close(api, session_id)
