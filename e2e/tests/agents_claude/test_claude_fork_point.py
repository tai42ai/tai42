"""The point a fork of a ``claude_code`` session copies the conversation up to, in each state the engine's ledger of
turns can stand in: before a turn, whole, after a rewind, beside a turn the engine began by itself, after a turn
never sent; nothing copied where there is nothing before the point; and the points the engine refuses, each with its
text."""

from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

import pytest

from tai42_e2e.connections import disconnect_all, start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import close, event
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.wire import conversation_files

from ._claude_conversation import (
    COMPACTED,
    NO_POINT,
    SESSION_START_HOOK,
    coded_error,
    connects,
    conversation,
    conversing,
    copied,
    engine_died,
    fork_refused,
    kept_conversation,
    ledger,
    ran_to_end,
    said,
    tell_to_open_a_turn,
)
from ._claude_support import CLAUDE_CODE, ENGINE_SCRIPTS, engine_home, forked, play, rewound

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

#: What a turn Claude Code began by itself says in the conversation.
OWN_TURN = ["a turn of the engine's own", "a part of its reply"]


@pytest.mark.parametrize(("turn", "expected"), [(1, ["hook_success"]), (2, ["hook_success", "one", "reply to one"])])
async def test_a_fork_before_a_turn_copies_up_to_the_entry_before_its_message(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], turn: int, expected: list[str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, kind_settings=SESSION_START_HOOK)
    await said(api, source, "one", "two")
    fork = await forked(api, source, turn=turn)
    assert copied(claude_agent_stack, fork) == expected
    marked = await event(api, source, "session.forked")
    assert marked["data"] == {"session": fork, "turn": turn}
    await close(api, fork)
    await close(api, source)


async def test_a_fork_with_no_turn_copies_the_conversation_whole(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, source, "one", "two")
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == ["one", "reply to one", "two", "reply to two"]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_a_rewind_no_turn_followed_copies_up_to_the_cut(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, source, "one", "two")
    assert await rewound(api, source, 2) is False
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == ["one", "reply to one"]
    await close(api, fork)
    await close(api, source)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("begins_echoed_turns.py", ["one", "reply to one"]),
        ("begins_unechoed_turns.py", ["one", "reply to one", *OWN_TURN]),
    ],
)
async def test_a_fork_beside_a_turn_the_engine_runs_unopened_copies_up_to_its_echo_or_as_the_file_stands(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], script: str, expected: list[str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, script, keep_running=True)
    await said(api, source, "one")
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == expected
    await close(api, fork)
    await close(api, source)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("begins_echoed_turns.py", ["one", "reply to one"]),
        ("begins_unechoed_turns.py", ["one", "reply to one", *OWN_TURN]),
    ],
)
async def test_a_fork_before_a_turn_folded_into_one_the_engine_began_copies_up_to_where_that_one_began(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], script: str, expected: list[str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, script, keep_running=True)
    await said(api, source, "one", "two")
    fork = await forked(api, source, turn=2)
    assert copied(claude_agent_stack, fork) == expected
    await close(api, fork)
    await close(api, source)


@pytest.mark.parametrize("script", ["dies_in_echoed_turn.py", "dies_in_unechoed_turn.py"])
@pytest.mark.parametrize(
    ("later", "in_flight"),
    [("converses.py", []), ("opens_a_notification_turn.py", OWN_TURN)],
)
async def test_a_fork_after_a_turn_the_engine_died_in_unopened_and_a_later_turn_copies_whole(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], script: str, later: str, in_flight: list[str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, script, keep_running=True)
    await said(api, source, "one")
    await engine_died(api, source)
    play(claude_agent_stack, ENGINE_SCRIPTS / later)
    await said(api, source, "two")
    if later == "opens_a_notification_turn.py":
        await event(api, source, "turn.ended", count=3)
    fork = await forked(api, source)
    whole = conversation(engine_home(claude_agent_stack, source))
    assert whole[:6] == ["one", "reply to one", *OWN_TURN, "two", "reply to two"]
    # The echoed turn the notification's script leaves running is no part of the copy: its line stands.
    assert copied(claude_agent_stack, fork) == whole[: len(whole) - len(in_flight)]
    await close(api, fork)
    await close(api, source)


async def test_an_echoed_turn_held_behind_an_unechoed_one_keeps_its_line_and_the_notification_s_turn_has_no_point(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, "opens_a_notification_turn.py", keep_running=True)
    await said(api, source, "one")
    notified = await event(api, source, "turn.ended", count=2)
    assert notified["turn"] == 2
    lines = ledger(engine_home(claude_agent_stack, source))
    assert [line.split(" ")[0] for line in lines] == ["1", "unopened"]
    assert await fork_refused(api, source, 2) == NO_POINT.format(2)
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == ["one", "reply to one", *OWN_TURN]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_an_engine_turn_s_open_was_refused_and_a_notification_s_turn_ran_copies_whole(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, source = await conversing(stack, uniq, "opens_a_notification_turn_when_told.py", keep_running=True)
    await said(api, source, "one")
    home = engine_home(stack, source)
    await disconnect_all(api, CLAUDE_CODE)
    tell_to_open_a_turn(home)
    refused = await coded_error(api, source, "credential_unresolved")
    assert refused["turn"] == 0
    await start_connect(api, CLAUDE_CODE, way="api_key", fields={"anthropic_api_key": uniq("key")})
    tell_to_open_a_turn(home)
    notified = await event(api, source, "turn.ended", count=2)
    assert notified["turn"] == 2
    fork = await forked(api, source)
    assert copied(stack, fork) == conversation(home) == ["one", "reply to one", *OWN_TURN]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_after_a_turn_the_engine_began_was_crossed_by_a_turn_never_sent_copies_whole(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, "crosses_an_unsent_turn.py", keep_running=True)
    await said(api, source, "one")
    await ran_to_end(api, source, "two")
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == ["one", "reply to one", *OWN_TURN]
    await close(api, fork)
    await close(api, source)


async def test_a_fork_at_the_empty_point_after_a_clear_copies_nothing_and_the_fork_begins_a_conversation(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, source, "one", "/clear", "three")
    fork = await forked(api, source, turn=3)
    assert copied(claude_agent_stack, fork) == []
    await _begins_a_conversation(claude_agent_stack, api, fork)
    await close(api, fork)
    await close(api, source)


async def test_a_fork_of_a_session_with_no_turn_copies_nothing(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    fork = await forked(api, source)
    assert copied(claude_agent_stack, fork) == []
    await _begins_a_conversation(claude_agent_stack, api, fork)
    await close(api, fork)
    await close(api, source)


async def test_a_fork_of_a_session_whose_turns_sent_nothing_copies_nothing(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq, "sends_no_turn.py")
    await ran_to_end(api, source, "one")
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
    api, source = await conversing(claude_agent_stack, uniq, "sends_no_turn.py")
    await ran_to_end(api, source, "one")
    assert await fork_refused(api, source, 1) == NO_POINT.format(1)
    await close(api, source)


async def test_a_fork_before_a_turn_behind_a_compaction_is_refused_and_one_after_it_copies_the_summary(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source = await conversing(claude_agent_stack, uniq)
    await said(api, source, "zero", "/compact", "three")
    assert await fork_refused(api, source, 2) == COMPACTED.format(2)
    fork = await forked(api, source, turn=3)
    assert copied(claude_agent_stack, fork) == ["zero", "reply to zero", "/compact", "compact_boundary", "a summary"]
    await close(api, fork)
    await close(api, source)


async def _begins_a_conversation(stack: TaiStack, api: ApiClient, fork: str) -> None:
    """Assert the fork's first turn begins a new conversation, whose id the fork's engine then keeps."""
    await said(api, fork, "first")
    home = engine_home(stack, fork)
    assert connects(home) == [{"resume": None, "resume_session_at": None}]
    assert kept_conversation(home) is not None
