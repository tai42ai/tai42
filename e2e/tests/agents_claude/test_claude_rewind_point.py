"""A rewind of a ``claude_code`` session to its point before a turn: the files restored with the conversation where
they are checkpointed, the conversation cut and gone on from at the point; the point before the first turn, after a
clear and after a session start hook; a second rewind to an earlier turn; and the rewinds refused, each with its
text and nothing moved."""

from __future__ import annotations

import signal
from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import close
from tai42_e2e.stack import TaiStack

from ._claude_conversation import (
    CHECKPOINTS,
    COMPACTED,
    NO_POINT,
    NOTES,
    SAID,
    SESSION_START_HOOK,
    WRITES,
    asked,
    cleared,
    compacted,
    conversation,
    conversing,
    first_message,
    hook_entry,
    kept_conversation,
    kept_entries,
    ledger,
    recorded_rewind,
    rewind_refused,
    rewound,
    said,
    transcript,
    wrote,
)
from ._claude_support import engine_home, sent_turn, session_workspace, signal_claude_code, turn_ended

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("checkpoints", [True, False])
async def test_a_rewind_cuts_the_conversation_and_the_next_turn_goes_on_from_its_point_then_plainly(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], checkpoints: bool
) -> None:
    stack = claude_agent_stack
    settings = {**WRITES, **(CHECKPOINTS if checkpoints else {})}
    api, session_id = await conversing(stack, uniq, kind_settings=settings)
    await wrote(api, llm_stub, stack, session_id, "one", "two")
    home = engine_home(stack, session_id)
    message = first_message(home, 2)

    assert await rewound(api, session_id, 2) is checkpoints
    notes = session_workspace(stack, session_id) / NOTES
    assert notes.read_text(encoding="utf-8") == ("one" if checkpoints else "two")
    assert ledger(home)[-1] == f"cut {message}"
    conversation_id = kept_conversation(home)
    await said(api, llm_stub, session_id, "three", "four")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "three"]
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "reply to three", "four"]
    assert kept_conversation(home) == conversation_id
    await close(api, session_id)


async def test_a_rewind_to_before_the_first_turn_begins_a_new_conversation_at_the_next_connect(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "one")
    assert await rewound(api, session_id, 1) is False
    home = engine_home(claude_agent_stack, session_id)
    assert ledger(home)[-1] == "cut empty"
    await said(api, llm_stub, session_id, "two")
    assert asked(llm_stub, "two", SAID) == ["two"]
    assert conversation(home) == ["two", "reply to two"]
    await close(api, session_id)


async def test_a_rewind_to_the_first_turn_after_a_clear_takes_the_empty_point_and_keeps_the_next_conversation(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "one")
    await cleared(api, session_id)
    await said(api, llm_stub, session_id, "three")
    assert await rewound(api, session_id, 3) is False
    home = engine_home(claude_agent_stack, session_id)
    assert (ledger(home)[-1], kept_conversation(home)) == ("cut empty", None)
    await said(api, llm_stub, session_id, "four")
    assert asked(llm_stub, "four", SAID) == ["four"]
    assert conversation(home) == ["four", "reply to four"]
    await close(api, session_id)


async def test_a_rewind_to_before_the_first_turn_after_a_session_start_hook_goes_on_from_the_hook_s_entry(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq, kind_settings=SESSION_START_HOOK)
    await said(api, llm_stub, session_id, "one")
    home = engine_home(claude_agent_stack, session_id)
    message = first_message(home, 1)
    assert await rewound(api, session_id, 1) is False
    assert ledger(home)[-1] == f"cut {message}"
    await said(api, llm_stub, session_id, "again")
    assert asked(llm_stub, "again", (*SAID, "again")) == ["again"]
    assert any(hook_entry(entry) for entry in kept_entries(home))
    await close(api, session_id)


async def test_a_second_rewind_to_an_earlier_turn_restores_the_files_again_and_answers_its_own_result(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings={**WRITES, **CHECKPOINTS})
    await wrote(api, llm_stub, stack, session_id, "one", "two", "three")
    home = engine_home(stack, session_id)
    message = first_message(home, 2)
    notes = session_workspace(stack, session_id) / NOTES
    assert await rewound(api, session_id, 3) is True
    assert notes.read_text(encoding="utf-8") == "two"
    assert await rewound(api, session_id, 2, count=2) is True
    assert notes.read_text(encoding="utf-8") == "one"
    assert ledger(home)[-1] == f"cut {message}"
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_never_sent_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq)
    number = await sent_turn(api, session_id, "one")
    # Claude Code is killed as it starts, before it reads the turn's message.
    signal_claude_code(stack, session_id, signal.SIGKILL)
    await turn_ended(api, session_id, number)
    home = engine_home(stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, 1) == NO_POINT.format(1)
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_a_clear_left_behind_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "one")
    await cleared(api, session_id)
    await said(api, llm_stub, session_id, "three")
    home = engine_home(claude_agent_stack, session_id)
    before = (ledger(home), conversation(home))
    assert await rewind_refused(api, session_id, 1) == NO_POINT.format(1)
    assert (ledger(home), conversation(home)) == before
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_behind_a_compaction_is_refused_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "zero", "one")
    await compacted(api, llm_stub, session_id)
    await said(api, llm_stub, session_id, "three")
    home = engine_home(claude_agent_stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, 2) == COMPACTED.format(2)
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)


async def test_claude_code_s_refusal_of_the_rewind_s_connect_is_the_rewind_s_and_nothing_moves(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings={**WRITES, **CHECKPOINTS})
    await wrote(api, llm_stub, stack, session_id, "one")
    home = engine_home(stack, session_id)
    conversation_id = kept_conversation(home)
    assert conversation_id is not None
    before = (ledger(home), conversation(home))
    # The conversation's file taken off the home: Claude Code has no conversation to go on with.
    kept = transcript(home, conversation_id)
    aside = kept.rename(kept.with_suffix(".aside"))
    refusal = await rewind_refused(api, session_id, 1)
    aside.rename(kept)
    assert refusal.startswith("No conversation found with session ID")
    assert (ledger(home), conversation(home), recorded_rewind(home)) == (*before, None)
    await close(api, session_id)
