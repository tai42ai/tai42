"""A rewind of a ``claude_code`` session to its point before a turn: the files restored with the conversation where
they are checkpointed, the conversation cut and gone on from at the point; the point before the first turn, after a
clear, after a session start hook, before the ``/compact`` turn and before the turn an automatic compaction ran in; a
second rewind to an earlier turn; a turn
under the cut whose Claude Code was killed; a prompt folded into a turn of Claude Code's own; and the rewinds
refused, each with its text and nothing moved."""

from __future__ import annotations

import signal
from collections.abc import Callable
from typing import Final

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import SESSION_DEADLINE, close
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for

from ._claude_conversation import (
    CHECKPOINTS,
    CLEAR_COMMAND,
    COMPACTED,
    NO_POINT,
    NOTES,
    SAID,
    SESSION_START_HOOK,
    SESSION_START_SAID,
    SUMMARY,
    SUMMARY_TEXT,
    WRITES,
    asked,
    call_texts,
    cleared,
    compacted,
    conversation,
    conversing,
    folded,
    kept_conversation,
    kept_entries,
    ledger,
    lines_below,
    notified,
    ran_to_end,
    recorded_rewind,
    reply,
    rewind_refused,
    rewound,
    said,
    sent_nothing,
    wrote,
)
from ._claude_support import BASH_ALLOWED, claude_code_pids, engine_home, session_workspace, signal_claude_code

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: A template's settings under which Claude Code compacts by itself once a reply reports a context near its window.
_AUTO_COMPACTING: Final = {"settings": {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"}}}

#: The context the reply to the second turn reports: past the window's threshold.
_REPORTED_CONTEXT: Final = {"input_tokens": 170000, "output_tokens": 10}

# Long enough that the conversation holds about the context reported; a shorter one has Claude Code compact to the
# turn's prompt alone, which keeps no point before the turn.
_LONG_ONE: Final = "one " + "lorem ipsum " * 25000
_LONG_TWO: Final = "two " + "dolor sit " * 25000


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
    kept = lines_below(home, 2)

    assert await rewound(api, session_id, 2) is checkpoints
    notes = session_workspace(stack, session_id) / NOTES
    assert notes.read_text(encoding="utf-8") == ("one" if checkpoints else "two")
    assert ledger(home) == kept
    conversation_id = kept_conversation(home)
    await said(api, llm_stub, session_id, "three", "four")
    assert asked(llm_stub, "three", SAID) == ["one", "reply to one", "three"]
    assert asked(llm_stub, "four", SAID) == ["one", "reply to one", "three", "reply to three", "four"]
    assert kept_conversation(home) == conversation_id
    await close(api, session_id)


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
    api, session_id = await conversing(stack, uniq, kind_settings=_AUTO_COMPACTING)
    llm_stub.script([reply("one"), {**reply("two"), "usage": _REPORTED_CONTEXT}, {"content": SUMMARY}, reply("three")])
    for text in (_LONG_ONE, _LONG_TWO, "three"):
        await ran_to_end(api, session_id, text)
    compactions = [
        entry["compactMetadata"] for entry in kept_entries(engine_home(stack, session_id)) if "compactMetadata" in entry
    ]
    assert [compaction["trigger"] for compaction in compactions] == ["auto"]
    assert await rewound(api, session_id, 3) is False
    await said(api, llm_stub, session_id, "four")
    texts = call_texts(llm_stub, "four")
    assert any(SUMMARY_TEXT in text for text in texts)
    assert [text for text in texts if text in (*SAID, _LONG_ONE, _LONG_TWO)] == ["reply to two", "four"]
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
    killed = signal_claude_code(stack, session_id, signal.SIGKILL)
    wait_for(
        lambda: killed not in claude_code_pids(stack, session_id),
        deadline=SESSION_DEADLINE,
        message=f"the Claude Code of {session_id} never ended",
    )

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
