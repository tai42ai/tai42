"""The point a fork of a ``claude_code`` session copies the conversation up to, in each state the engine's ledger of
turns can stand in: before a turn, whole, after a rewind, after a turn Claude Code began by itself, after a turn
never sent; nothing copied where there is nothing before the point; and the points the engine refuses, each with its
text."""

from __future__ import annotations

import signal
from collections.abc import Callable
from uuid import uuid4

import pytest

from tai42_e2e.connections import disconnect_all, start_connect
from tai42_e2e.engine_code import conversation_files
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import close, event
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for

from ._claude_conversation import (
    COMPACTED,
    NO_POINT,
    SAID,
    SESSION_START_HOOK,
    SHELL,
    SUMMARY_TEXT,
    asked,
    cleared,
    coded_error,
    compacted,
    conversation,
    conversing,
    copied,
    copied_entries,
    engine_died,
    fork_refused,
    forked,
    hook_entry,
    kept_conversation,
    reply,
    rewound,
    run_in_background,
    said,
    spoken,
    waits_for,
)
from ._claude_support import (
    CLAUDE_CODE,
    engine_home,
    kill_engine,
    sent_turn,
    session_workspace,
    signal_claude_code,
    turn_ended,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


@pytest.mark.parametrize(("turn", "expected"), [(1, []), (2, ["one", "reply to one"])])
async def test_a_fork_before_a_turn_copies_up_to_the_entry_before_its_message(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], turn: int, expected: list[str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, kind_settings=SESSION_START_HOOK)
    await said(api, llm_stub, source, "one", "two")
    fork = await forked(api, source, turn=turn)
    entries = copied_entries(claude_agent_stack, fork)
    assert (hook_entry(entries[0]), spoken(entries)) == (True, expected)
    marked = await event(api, source, "session.forked")
    assert marked["data"] == {"session": fork, "turn": turn}
    await close(api, fork)
    await close(api, source)


async def test_a_fork_with_no_turn_copies_the_conversation_whole(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, source, "one", "two")
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == ["one", "reply to one", "two", "reply to two"]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_a_rewind_no_turn_followed_copies_up_to_the_cut(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, source, "one", "two")
    assert await rewound(api, source, 2) is False
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == ["one", "reply to one"]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_a_turn_the_engine_died_in_unopened_and_a_later_turn_copies_whole(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, keep_running=True, kind_settings=SHELL)
    go = session_workspace(stack, source) / "go"
    llm_stub.script([run_in_background(waits_for(go)), reply("one"), {"content": "noted"}])
    number = await sent_turn(api, source, "one")
    await turn_ended(api, source, number)
    llm_stub.hold()
    go.touch()
    # The task's end begins Claude Code's own turn, whose reply the model holds.
    wait_for(lambda: llm_stub.held_replies == 1, deadline=60, message="Claude Code never began a turn of its own")
    kill_engine(stack, source)
    await engine_died(api, source)
    llm_stub.reset()

    await said(api, llm_stub, source, "two")
    fork = await forked(api, source)
    whole = conversation(engine_home(stack, source))
    assert (whole[:2], whole[-2:]) == (["one", "reply to one"], ["two", "reply to two"])
    assert any(text.startswith("<task-notification>") for text in whole[2:-2])
    assert copied(stack, fork) == whole
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_an_engine_turn_s_open_was_refused_and_a_notification_s_turn_ran_copies_whole(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, keep_running=True, kind_settings=SHELL)
    first, second = (session_workspace(stack, source) / name for name in ("first", "second"))
    calls = [run_in_background(waits_for(path))["tool_call"] for path in (first, second)]
    llm_stub.script([{"tool_calls": calls}, reply("one"), {"content": "refused"}, {"content": "noted"}])
    number = await sent_turn(api, source, "one")
    await turn_ended(api, source, number)
    await disconnect_all(api, CLAUDE_CODE)
    first.touch()
    refused = await coded_error(api, source, "credential_unresolved")
    assert refused["turn"] == 0
    await start_connect(api, CLAUDE_CODE, way="api_key", fields={"anthropic_api_key": uniq("key")})
    second.touch()
    notified = await event(api, source, "turn.ended", count=2)
    assert notified["turn"] == 2
    fork = await forked(api, source)
    whole = conversation(engine_home(stack, source))
    assert (whole[:2], whole[-1]) == (["one", "reply to one"], "noted")
    assert copied(stack, fork) == whole
    await close(api, fork)
    await close(api, source)


async def test_a_fork_at_the_empty_point_after_a_clear_copies_nothing_and_the_fork_begins_a_conversation(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, source, "one")
    await cleared(api, source)
    await said(api, llm_stub, source, "three")
    fork = await forked(api, source, turn=3)
    assert copied(claude_agent_stack, fork) == []
    await _begins_a_conversation(claude_agent_stack, api, llm_stub, fork)
    await close(api, fork)
    await close(api, source)


async def test_a_fork_of_a_session_with_no_turn_copies_nothing(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == []
    await _begins_a_conversation(claude_agent_stack, api, llm_stub, fork)
    await close(api, fork)
    await close(api, source)


async def test_a_fork_of_a_session_whose_turns_sent_nothing_copies_nothing(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await _sent_nothing(claude_agent_stack, api, source)
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == []
    await close(api, fork)
    await close(api, source)


async def test_a_fork_of_a_stored_conversation_with_no_transcript_copies_nothing(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    home = engine_home(claude_agent_stack, source)
    home.mkdir(parents=True, exist_ok=True)
    (home / conversation_files.CONVERSATION_ID_FILE).write_text(f"{uuid4()}\n", encoding="utf-8")
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == []
    await close(api, fork)
    await close(api, source)


async def test_a_fork_before_a_turn_never_sent_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await _sent_nothing(claude_agent_stack, api, source)
    assert await fork_refused(api, source, 1) == NO_POINT.format(1)
    await close(api, source)


async def test_a_fork_before_a_turn_behind_a_compaction_is_refused_and_one_after_it_copies_the_summary(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, source, "zero", "one")
    await compacted(api, llm_stub, source)
    await said(api, llm_stub, source, "three")
    assert await fork_refused(api, source, 2) == COMPACTED.format(2)
    fork = await forked(api, source, turn=4)
    texts = copied(claude_agent_stack, fork)
    assert [entry.get("isCompactSummary") is True for entry in copied_entries(claude_agent_stack, fork)].count(
        True
    ) == 1
    assert ("three" in texts, SUMMARY_TEXT in "".join(texts)) == (False, True)
    await close(api, fork)
    await close(api, source)


async def _sent_nothing(stack: TaiStack, api: ApiClient, session_id: str) -> None:
    """Run a turn whose Claude Code is killed as it starts, before it reads the turn's message."""
    sent = await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    signal_claude_code(stack, session_id, signal.SIGKILL)
    await turn_ended(api, session_id, int(sent["turn"]))


async def _begins_a_conversation(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, fork: str) -> None:
    """Assert the fork's first turn begins a new conversation, whose id the fork's engine then keeps."""
    await said(api, llm_stub, fork, "first")
    assert asked(llm_stub, "first", (*SAID, "first")) == ["first"]
    assert kept_conversation(engine_home(stack, fork)) is not None
