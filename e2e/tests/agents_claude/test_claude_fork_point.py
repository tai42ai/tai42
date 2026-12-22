"""The point a fork of a ``claude_code`` session copies the conversation up to, in each state the engine's ledger of
turns can stand in: before a turn, whole, over rows holding a line separator, after a rewind, after a turn under the
cut whose Claude Code was killed, after a compaction, after a turn Claude Code began by itself, after a clear, after a
turn never sent, in the half-cut state; nothing copied where there is nothing before the point; and the points the
engine refuses, each with its text."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final
from uuid import uuid4

import pytest

from tai42_e2e.connections import disconnect_all, start_connect
from tai42_e2e.engine_code import conversation_files
from tai42_e2e.engine_home_files import kept_conversation, leave_half_cut
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_log import event
from tai42_e2e.session_setup import close
from tai42_e2e.stack import TaiStack

from ._claude_conversation import (
    AUTO_COMPACTING,
    CLEAR_COMMAND,
    COMPACTED,
    CUT,
    LONG_ONE,
    LONG_TWO,
    NO_POINT,
    SAID,
    SESSION_START_HOOK,
    SILENT_HOOK_AUTO_COMPACTING,
    SUMMARY_TEXT,
    asked,
    auto_compacted,
    auto_compacted_after_a_silent_hook,
    backgrounded,
    call_texts,
    claude_code_killed_and_engine_gone,
    cleared,
    coded_error,
    compacted,
    conversing,
    engine_died,
    first_call,
    fork_refused,
    forked,
    notified,
    reply,
    rewound,
    run_in_background,
    said,
    sent_nothing,
    waits_for,
)
from ._claude_home import conversation, copied, copied_entries, hook_entry, kept_entries, spoken
from ._claude_support import (
    BASH_ALLOWED,
    CLAUDE_CODE,
    SCRIPTED_LEG,
    content_blocks,
    content_texts,
    engine_home,
    kill_engine,
    model_held,
    sent_turn,
    session_workspace,
    tool_call,
    turn_ended,
)

pytestmark = [pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"), SCRIPTED_LEG]

#: A person's message, a tool's result and a reply, each holding a line separator of its own.
_SEPARATED_MESSAGE: Final = "one\u2028line"
_SEPARATED_OUTPUT: Final = "tool\u2028output"
_SEPARATED_REPLY: Final = "reply\u2028one"

#: A source's run of turns with a compaction among them.
type Compaction = Callable[[TaiStack, ApiClient, LlmStub, str], Awaitable[None]]


# Before turn 1 the hook's entry is the empty point, so nothing is copied.
@pytest.mark.parametrize(
    ("turn", "before", "hooked", "expected"), [(1, "one", False, []), (2, "two", True, ["one", "reply to one"])]
)
async def test_a_fork_before_a_turn_copies_up_to_the_entry_before_its_message(
    claude_agent_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    turn: int,
    before: str,
    hooked: bool,
    expected: list[str],
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, kind_settings=SESSION_START_HOOK)
    await said(api, llm_stub, source, "one", "two")
    fork = await forked(api, source, turn=turn)
    entries = copied_entries(claude_agent_stack, fork)
    assert (any(hook_entry(entry, "SessionStart") for entry in entries[:1]), spoken(entries)) == (hooked, expected)
    kept = kept_entries(engine_home(claude_agent_stack, source))
    (point,) = [entry["parentUuid"] for entry in kept if spoken([entry]) == [before]]
    assert [entry["forkedFrom"]["messageUuid"] for entry in entries[-1:]] == ([point] if hooked else [])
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


@pytest.mark.parametrize("turn", [None, 2])
async def test_a_fork_over_rows_holding_a_line_separator_sends_the_model_each_as_the_source_s_resume_does(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], turn: int | None
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, kind_settings=BASH_ALLOWED)
    printed = tool_call("Bash", command=f"printf '{_SEPARATED_OUTPUT}'", description="print")
    llm_stub.script([printed, {"content": _SEPARATED_REPLY}])
    await turn_ended(api, source, await sent_turn(api, source, _SEPARATED_MESSAGE))
    await said(api, llm_stub, source, "two")
    resumed = _separated(llm_stub, "two")
    assert resumed == [_SEPARATED_MESSAGE, _SEPARATED_OUTPUT, _SEPARATED_REPLY]
    fork = await forked(api, source, turn=turn)
    await said(api, llm_stub, fork, "next")
    assert _separated(llm_stub, "next") == resumed
    await close(api, fork)
    await close(api, source)


def _separated(llm_stub: LlmStub, text: str) -> list[str]:
    """Each text holding U+2028 the first call of the turn of ``text`` sent the model, a tool's result's among them,
    in order."""
    sent: list[str] = []
    for message in first_call(llm_stub, text)["messages"]:
        for block in content_blocks(message["content"]):
            if block["type"] == "text":
                sent.append(block["text"])
            elif block["type"] == "tool_result":
                sent += content_texts(block["content"])
    return [said for said in sent if "\u2028" in said]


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


@pytest.mark.timeout(240)
async def test_a_fork_after_a_rewind_and_a_turn_whose_claude_code_was_killed_goes_on_with_that_turn_and_not_the_dropped(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, keep_running=True)
    await said(api, llm_stub, source, "one", "two")
    assert await rewound(api, source, 2) is False
    await said(api, llm_stub, source, "three")
    await claude_code_killed_and_engine_gone(stack, api, source)
    fork = await forked(api, source)
    await said(api, llm_stub, fork, "next")
    assert asked(llm_stub, "next", (*SAID, "next")) == ["one", "reply to one", "three", "reply to three", "next"]
    await close(api, fork)
    await close(api, source)


async def _compacted_by_command(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, source: str) -> None:
    """Turns 1 to 4: ``zero``, ``one``, ``/compact``, which keeps ``reply to one``, and ``three``."""
    await said(api, llm_stub, source, "zero", "one")
    await compacted(api, llm_stub, source)
    await said(api, llm_stub, source, "three")


async def _compacted_by_itself(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, source: str) -> None:
    """Turns 1 to 4: ``LONG_ONE``, ``LONG_TWO``, ``three``, which Claude Code compacts before, keeping ``reply to
    two``, and ``four``."""
    await auto_compacted(stack, api, llm_stub, source)
    await said(api, llm_stub, source, "four")


@pytest.mark.timeout(240)
@pytest.mark.parametrize(
    ("compaction", "settings", "turn", "sent"),
    [
        pytest.param(_compacted_by_command, {}, None, ["reply to one", "three", "reply to three"], id="command_whole"),
        pytest.param(_compacted_by_command, {}, 4, ["reply to one"], id="command_before_a_later_turn"),
        pytest.param(
            _compacted_by_itself,
            AUTO_COMPACTING,
            None,
            ["reply to two", "three", "reply to three", "four", "reply to four"],
            id="automatic_whole",
        ),
        pytest.param(
            _compacted_by_itself,
            AUTO_COMPACTING,
            4,
            ["reply to two", "three", "reply to three"],
            id="automatic_before_a_later_turn",
        ),
    ],
)
async def test_a_fork_after_a_compaction_sends_the_model_the_summary_and_the_rows_it_kept(
    claude_agent_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    compaction: Compaction,
    settings: dict[str, object],
    turn: int | None,
    sent: list[str],
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, kind_settings=settings)
    await compaction(stack, api, llm_stub, source)
    fork = await forked(api, source, turn=turn)
    await said(api, llm_stub, fork, "next")
    texts = call_texts(llm_stub, "next")
    assert any(SUMMARY_TEXT in text for text in texts)
    spoken_before = (*SAID, "zero", "reply to zero", LONG_ONE, LONG_TWO, "next")
    assert [text for text in texts if text in spoken_before] == [*sent, "next"]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_a_turn_the_engine_died_in_unopened_and_a_later_turn_copies_whole(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, keep_running=True, kind_settings=BASH_ALLOWED)
    go = await backgrounded(stack, api, llm_stub, source, {"content": "noted"})
    llm_stub.hold()
    go.touch()
    # The task's end begins Claude Code's own turn, whose reply the model holds.
    await model_held(llm_stub)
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
    api, source = await conversing(stack, uniq, keep_running=True, kind_settings=BASH_ALLOWED)
    first, second = (session_workspace(stack, source) / name for name in ("first", "second"))
    calls = [run_in_background(waits_for(path))["tool_call"] for path in (first, second)]
    llm_stub.script([{"tool_calls": calls}, reply("one"), {"content": "refused"}, {"content": "noted"}])
    number = await sent_turn(api, source, "one")
    await turn_ended(api, source, number)
    await disconnect_all(api, CLAUDE_CODE, (await api.get(f"/api/sessions/{source}"))["owner"])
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


@pytest.mark.timeout(240)
async def test_a_fork_before_the_first_turn_after_a_clear_copies_the_clear_s_rows_alone_and_goes_on_from_them(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, llm_stub, source, "one")
    await cleared(api, source)
    await said(api, llm_stub, source, "three")
    fork = await forked(api, source, turn=3)
    entries = copied_entries(claude_agent_stack, fork)
    # The clear's caveat, its command and what the command printed.
    assert [entry.get("subtype", entry["type"]) for entry in entries] == ["user", "user", "local_command"]
    assert [CLEAR_COMMAND in text for text in spoken(entries)] == [True]
    home = engine_home(claude_agent_stack, fork)
    copy_id = kept_conversation(home)
    await said(api, llm_stub, fork, "four")
    assert asked(llm_stub, "four", SAID) == ["four"]
    assert any(CLEAR_COMMAND in text for text in call_texts(llm_stub, "four"))
    assert kept_conversation(home) == copy_id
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
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await sent_nothing(claude_agent_stack, api, source)
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == []
    await _begins_a_conversation(claude_agent_stack, api, llm_stub, fork)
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
    await sent_nothing(claude_agent_stack, api, source)
    assert await fork_refused(api, source, 1) == NO_POINT.format(1)
    await close(api, source)


async def test_a_fork_before_a_task_notification_s_turn_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, kind_settings=BASH_ALLOWED, keep_running=True)
    number = await notified(stack, api, llm_stub, source)
    assert await fork_refused(api, source, number) == NO_POINT.format(number)
    await close(api, source)


async def test_a_fork_before_a_turn_behind_a_compaction_is_refused_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await _compacted_by_command(claude_agent_stack, api, llm_stub, source)
    assert await fork_refused(api, source, 2) == COMPACTED.format(2)
    await close(api, source)


async def test_a_fork_before_a_turn_behind_an_automatic_compaction_after_a_silent_hook_is_refused_with_its_text(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, kind_settings=SILENT_HOOK_AUTO_COMPACTING)
    await auto_compacted_after_a_silent_hook(stack, api, llm_stub, source)
    assert await fork_refused(api, source, 2) == COMPACTED.format(2)
    await close(api, source)


@pytest.mark.timeout(240)
async def test_a_fork_in_the_half_cut_state_refuses_a_turn_the_cut_dropped_and_with_no_turn_copies_up_to_the_point(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq)
    await said(api, llm_stub, source, "one", "two", "three")
    leave_half_cut(engine_home(stack, source), 2)
    assert await fork_refused(api, source, 3) == CUT.format(3)
    fork = await forked(api, source)
    assert copied(stack, fork) == ["one", "reply to one"]
    await close(api, fork)
    await close(api, source)


async def _begins_a_conversation(stack: TaiStack, api: ApiClient, llm_stub: LlmStub, fork: str) -> None:
    """Assert the fork's first turn begins a new conversation, whose id the fork's engine then keeps."""
    await said(api, llm_stub, fork, "first")
    assert asked(llm_stub, "first", (*SAID, "first")) == ["first"]
    assert kept_conversation(engine_home(stack, fork)) is not None
