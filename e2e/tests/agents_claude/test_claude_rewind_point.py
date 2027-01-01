"""A rewind of a ``claude_code`` session to its point before a turn: the files restored with the conversation where
they are checkpointed, the conversation cut and gone on from at the point; behind a last line cut short on the disk;
the point before the first turn, after a clear, after a session start hook, before the ``/compact`` turn and before
the turn an automatic compaction ran in; a second rewind to an earlier turn; a turn under the cut whose Claude Code was
killed; a prompt folded into a turn of Claude Code's own; and the rewinds refused, each with its text and nothing
moved."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest

from tai42_e2e.engine_home_files import conversation_transcript, engine_down, kept_conversation, leave_half_cut
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack

from ._claude_conversation import (
    AUTO_COMPACTING,
    CHECKPOINTS,
    CLEAR_COMMAND,
    COMPACTED,
    CUT,
    LONG_ONE,
    LONG_TWO,
    NO_POINT,
    NOTES,
    SAID,
    SESSION_START_HOOK,
    SESSION_START_SAID,
    SILENT_HOOK_AUTO_COMPACTING,
    SUMMARY_TEXT,
    WRITES,
    asked,
    auto_compacted,
    auto_compacted_after_a_silent_hook,
    call_texts,
    claude_code_killed_and_engine_gone,
    cleared,
    compacted,
    conversing,
    folded,
    forked,
    notified,
    rewind_refused,
    rewound,
    said,
    sent_nothing,
    session_start_hook,
    wrote,
)
from ._claude_home import conversation, ledger, lines_below, recorded_rewind
from ._claude_support import BASH_ALLOWED, SCRIPTED_LEG, engine_home, session_workspace

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

#: The workspace file that holds a line for each Claude Code the engine connected, and the hook that writes it.
_CONNECTS: Final = "connects.txt"
_CONNECTS_NOTED: Final = session_start_hook(f"echo one >> {_CONNECTS}")


@pytest.mark.timeout(240)
@pytest.mark.parametrize("checkpoints", [True, False])
async def test_a_rewind_cuts_the_conversation_and_the_next_turn_goes_on_from_its_point_then_plainly(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], checkpoints: bool
) -> None:
    stack = claude_agent_stack
    settings = {**WRITES, **_CONNECTS_NOTED, **(CHECKPOINTS if checkpoints else {})}
    api, session_id = await conversing(stack, uniq, kind_settings=settings)
    await wrote(api, llm_stub, stack, session_id, "one", "two")
    home = engine_home(stack, session_id)
    kept = lines_below(home, 2)
    connects = session_workspace(stack, session_id) / _CONNECTS
    before = len(connects.read_text(encoding="utf-8").splitlines())

    assert await rewound(api, session_id, 2) is checkpoints
    # The restore of the files alone needs a Claude Code.
    assert len(connects.read_text(encoding="utf-8").splitlines()) - before == (1 if checkpoints else 0)
    notes = session_workspace(stack, session_id) / NOTES
    assert notes.read_text(encoding="utf-8") == ("one" if checkpoints else "two")
    assert ledger(home) == kept
    conversation_id = kept_conversation(home)
    await said(api, llm_stub, session_id, "three", "four")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "three"]
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "reply to three", "four"]
    assert kept_conversation(home) == conversation_id
    await close(api, session_id)


@pytest.mark.timeout(240)
async def test_a_rewind_behind_a_last_line_cut_short_drops_the_turns_for_good(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq)
    await said(api, llm_stub, session_id, "one", "two")
    home = engine_home(stack, session_id)
    engine_down(home)
    conversation_id = kept_conversation(home)
    assert conversation_id is not None
    _cut_last_line_short(conversation_transcript(home, conversation_id))

    assert await rewound(api, session_id, 2) is False
    await said(api, llm_stub, session_id, "three", "four")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "three"]
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "reply to three", "four"]
    fork = await forked(api, session_id)
    await said(api, llm_stub, fork, "next")
    assert asked(llm_stub, "next", (*SAID, "next")) == [
        "one",
        "reply to one",
        "three",
        "reply to three",
        "four",
        "reply to four",
        "next",
    ]
    await close(api, fork)
    await close(api, session_id)


def _cut_last_line_short(path: Path) -> None:
    """Cut the last line of the transcript ``path`` short inside a string value, as a kill inside Claude Code's write
    may leave it. Cut where a value is still awaited, the line would take in what is written behind it."""
    whole = path.read_text(encoding="utf-8").removesuffix("\n")
    last = whole.rpartition("\n")[2]
    key = '"type":"'
    inside = last.index(key) + len(key) + 1
    path.write_text(whole[: len(whole) - len(last) + inside], encoding="utf-8")


async def test_a_rewind_to_before_the_first_turn_keeps_the_conversation_and_sends_the_model_the_next_input_alone(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "one")
    home = engine_home(claude_agent_stack, session_id)
    conversation_id = kept_conversation(home)
    assert await rewound(api, session_id, 1) is False
    assert ledger(home) == []
    await said(api, llm_stub, session_id, "two")
    assert asked(llm_stub, "two", SAID) == ["two"]
    assert kept_conversation(home) == conversation_id
    await close(api, session_id)


async def test_a_rewind_to_the_first_turn_after_a_clear_goes_on_from_the_clear_s_rows_in_the_same_conversation(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "one")
    await cleared(api, session_id)
    await said(api, llm_stub, session_id, "three")
    home = engine_home(claude_agent_stack, session_id)
    conversation_id = kept_conversation(home)
    kept = lines_below(home, 3)
    assert await rewound(api, session_id, 3) is False
    assert ledger(home) == kept
    await said(api, llm_stub, session_id, "four")
    assert asked(llm_stub, "four", SAID) == ["four"]
    assert any(CLEAR_COMMAND in text for text in call_texts(llm_stub, "four"))
    assert kept_conversation(home) == conversation_id
    await close(api, session_id)


async def test_a_rewind_to_before_the_first_turn_after_a_session_start_hook_sends_the_model_the_hook_s_context_alone(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq, kind_settings=SESSION_START_HOOK)
    await said(api, llm_stub, session_id, "one")
    home = engine_home(claude_agent_stack, session_id)
    assert await rewound(api, session_id, 1) is False
    assert ledger(home) == []
    await said(api, llm_stub, session_id, "again")
    assert asked(llm_stub, "again", (*SAID, "again")) == ["again"]
    assert any(SESSION_START_SAID in text for text in call_texts(llm_stub, "again"))
    await close(api, session_id)


async def test_a_second_rewind_to_an_earlier_turn_restores_the_files_again_and_answers_its_own_result(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings={**WRITES, **CHECKPOINTS})
    await wrote(api, llm_stub, stack, session_id, "one", "two", "three")
    home = engine_home(stack, session_id)
    kept = lines_below(home, 2)
    notes = session_workspace(stack, session_id) / NOTES
    assert await rewound(api, session_id, 3) is True
    assert notes.read_text(encoding="utf-8") == "two"
    assert await rewound(api, session_id, 2, count=2) is True
    assert notes.read_text(encoding="utf-8") == "one"
    assert ledger(home) == kept
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_never_sent_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq)
    await sent_nothing(stack, api, session_id)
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


async def test_a_rewind_to_before_a_turn_behind_an_automatic_compaction_after_a_silent_hook_is_refused_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings=SILENT_HOOK_AUTO_COMPACTING)
    await auto_compacted_after_a_silent_hook(stack, api, llm_stub, session_id)
    home = engine_home(stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, 2) == COMPACTED.format(2)
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_the_half_cut_state_left_its_line_is_refused_with_the_cut_s_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq)
    await said(api, llm_stub, session_id, "one", "two", "three")
    home = engine_home(stack, session_id)
    leave_half_cut(home, 2)
    before = (ledger(home), recorded_rewind(home))
    assert await rewind_refused(api, session_id, 3) == CUT.format(3)
    assert (ledger(home), recorded_rewind(home)) == before
    await close(api, session_id)


@pytest.mark.timeout(240)
async def test_a_rewind_to_before_the_compact_turn_goes_on_from_the_summary_and_the_messages_it_kept(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, session_id, "zero", "one")
    await compacted(api, llm_stub, session_id)
    await said(api, llm_stub, session_id, "three")
    assert await rewound(api, session_id, 3) is False
    await said(api, llm_stub, session_id, "four")
    texts = call_texts(llm_stub, "four")
    assert any(SUMMARY_TEXT in text for text in texts)
    assert [text for text in texts if text in (*SAID, "zero", "reply to zero")] == ["reply to one", "four"]
    await close(api, session_id)


async def test_a_rewind_to_before_the_turn_an_automatic_compaction_ran_in_goes_on_from_the_summary_and_the_kept_rows(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings=AUTO_COMPACTING)
    await auto_compacted(stack, api, llm_stub, session_id)
    assert await rewound(api, session_id, 3) is False
    await said(api, llm_stub, session_id, "four")
    texts = call_texts(llm_stub, "four")
    assert any(SUMMARY_TEXT in text for text in texts)
    assert [text for text in texts if text in (*SAID, LONG_ONE, LONG_TWO)] == ["reply to two", "four"]
    await close(api, session_id)


@pytest.mark.timeout(240)
async def test_a_turn_under_the_cut_whose_claude_code_was_killed_is_the_conversation_s_and_a_rewind_to_it_is_taken(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings={**WRITES, **CHECKPOINTS}, keep_running=True)
    await wrote(api, llm_stub, stack, session_id, "one", "two")
    assert await rewound(api, session_id, 2) is True
    await wrote(api, llm_stub, stack, session_id, "three")
    await claude_code_killed_and_engine_gone(stack, api, session_id)

    await said(api, llm_stub, session_id, "four")
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "reply to three", "four"]
    assert await rewound(api, session_id, 3, count=2) is True
    assert (session_workspace(stack, session_id) / NOTES).read_text(encoding="utf-8") == "one"
    await close(api, session_id)


@pytest.mark.timeout(240)
async def test_a_rewind_to_before_a_prompt_folded_into_a_turn_of_claude_code_s_own_drops_it_for_good(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings=BASH_ALLOWED, keep_running=True)
    number = await folded(stack, api, llm_stub, session_id)
    assert await rewound(api, session_id, number) is False
    await said(api, llm_stub, session_id, "three", "four")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "three"]
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "reply to three", "four"]
    fork = await forked(api, session_id)
    await said(api, llm_stub, fork, "next")
    assert asked(llm_stub, "next", (*SAID, "next")) == [
        "one",
        "reply to one",
        "three",
        "reply to three",
        "four",
        "reply to four",
        "next",
    ]
    await close(api, fork)
    await close(api, session_id)


async def test_a_rewind_to_before_a_task_notification_s_turn_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings=BASH_ALLOWED, keep_running=True)
    number = await notified(stack, api, llm_stub, session_id)
    home = engine_home(stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, number) == NO_POINT.format(number)
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)
