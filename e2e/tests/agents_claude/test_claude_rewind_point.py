"""A rewind of a ``claude_code`` session to its point before a turn: the files restored with the conversation where
they are checkpointed, the conversation cut and gone on from at the point; the point in each state of the engine's
ledger of turns; a second rewind to an earlier turn; and the rewinds refused, each with its text and nothing moved."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.session_driving import close, event
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.scripted_engine.conversing import OWN_TURN
from tai42_e2e_fixtures.scripted_engine.conversing_views import (
    COMPACTED,
    NO_POINT,
    RUNNING,
    acts_named,
    claude_acts,
    connects,
)

from ._claude_conversation import (
    CHECKPOINTS,
    SESSION_START_HOOK,
    conversation,
    conversing,
    copied,
    forked,
    kept_conversation,
    ledger,
    new_engine_life,
    ran_to_end,
    recorded_rewind,
    rewind_refused,
    rewound,
    said,
)
from ._claude_support import ENGINE_SCRIPTS, engine_home, play

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")


def _first_message(home: Path, turn: int) -> str:
    """The uuid of the first message of ``turn`` in the engine's ledger of turns on ``home``."""
    (line,) = [line for line in ledger(home) if line.split(" ")[0] == str(turn)]
    return line.split(" ")[1]


def _restored(home: Path) -> list[str]:
    """The message each restore of the files on the engine's ``home`` went back to, in order."""
    return [act["rewind_files"] for act in claude_acts(home) if "rewind_files" in act]


@pytest.mark.parametrize("checkpoints", [True, False])
async def test_a_rewind_cuts_the_conversation_and_the_next_turn_goes_on_from_its_point_then_plainly(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], checkpoints: bool
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, kind_settings=CHECKPOINTS if checkpoints else {})
    await said(api, session_id, "one", "two")
    home = engine_home(stack, session_id)
    message = _first_message(home, 2)
    acted = len(acts_named(home))

    assert await rewound(api, session_id, 2) is checkpoints
    assert acts_named(home)[acted:] == (["connect", "rewind_files", "disconnect"] if checkpoints else [])
    assert _restored(home) == ([message] if checkpoints else [])
    assert ledger(home)[-1] == f"cut {message}"
    conversation_id = kept_conversation(home)
    await said(api, session_id, "three", "four")
    at_point, plain = connects(home)[-2:]
    assert (at_point["resume"], at_point["resume_session_at"] is not None) == (conversation_id, True)
    assert plain == {"resume": conversation_id, "resume_session_at": None}
    await close(api, session_id)


async def test_a_rewind_to_before_the_first_turn_begins_a_new_conversation_at_the_next_connect(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, session_id, "one")
    assert await rewound(api, session_id, 1) is False
    home = engine_home(claude_agent_stack, session_id)
    assert ledger(home)[-1] == "cut empty"
    await said(api, session_id, "two")
    assert connects(home)[-1] == {"resume": None, "resume_session_at": None}
    assert conversation(home) == ["two", "reply to two"]
    await close(api, session_id)


async def test_a_rewind_to_the_first_turn_after_a_clear_takes_the_empty_point_and_keeps_the_next_conversation(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, session_id, "one", "/clear", "three")
    assert await rewound(api, session_id, 3) is False
    home = engine_home(claude_agent_stack, session_id)
    assert (ledger(home)[-1], kept_conversation(home)) == ("cut empty", None)
    await said(api, session_id, "four")
    assert connects(home)[-1] == {"resume": None, "resume_session_at": None}
    assert conversation(home) == ["four", "reply to four"]
    await close(api, session_id)


async def test_a_rewind_to_before_the_first_turn_after_a_session_start_hook_goes_on_from_the_hook_s_entry(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq, kind_settings=SESSION_START_HOOK)
    await said(api, session_id, "one")
    assert await rewound(api, session_id, 1) is False
    await said(api, session_id, "again")
    home = engine_home(claude_agent_stack, session_id)
    assert connects(home)[-1]["resume_session_at"] is not None
    assert conversation(home) == ["hook_success", "one", "reply to one", "again", "reply to again"]
    await close(api, session_id)


@pytest.mark.parametrize(
    ("script", "kept"),
    [
        ("begins_echoed_turns.py", ["one", "reply to one"]),
        ("begins_unechoed_turns.py", ["one", "reply to one", *OWN_TURN]),
    ],
)
async def test_a_rewind_to_before_a_turn_folded_into_one_the_engine_began_cuts_where_that_one_began(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str], script: str, kept: list[str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, script, keep_running=True)
    await said(api, session_id, "one", "two")
    play(stack, ENGINE_SCRIPTS / "converses.py")
    await new_engine_life(api, session_id)
    assert await rewound(api, session_id, 2) is False
    fork = await forked(api, session_id)
    assert copied(stack, fork) == kept
    await close(api, fork)
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_never_sent_that_crossed_one_the_engine_began_cuts_before_that_one(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, "crosses_an_unsent_turn.py", keep_running=True)
    await said(api, session_id, "one")
    await ran_to_end(api, session_id, "two")
    assert await rewound(api, session_id, 2) is False
    fork = await forked(api, session_id)
    assert copied(stack, fork) == ["one", "reply to one"]
    await close(api, fork)
    await close(api, session_id)


async def test_a_second_rewind_to_an_earlier_turn_restores_the_files_again_and_answers_its_own_result(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq, kind_settings=CHECKPOINTS)
    await said(api, session_id, "one", "two", "three")
    home = engine_home(claude_agent_stack, session_id)
    messages = [_first_message(home, turn) for turn in (3, 2)]
    assert await rewound(api, session_id, 3) is True
    assert await rewound(api, session_id, 2, count=2) is True
    assert _restored(home) == messages
    assert ledger(home)[-1] == f"cut {messages[1]}"
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_never_sent_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq, "sends_no_turn.py")
    await ran_to_end(api, session_id, "one")
    home = engine_home(claude_agent_stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, 1) == NO_POINT.format(1)
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_a_clear_left_behind_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, session_id, "one", "/clear", "three")
    home = engine_home(claude_agent_stack, session_id)
    before = (ledger(home), conversation(home))
    assert await rewind_refused(api, session_id, 1) == NO_POINT.format(1)
    assert (ledger(home), conversation(home)) == before
    await close(api, session_id)


async def test_a_rewind_to_before_a_notification_s_turn_is_refused_with_the_no_point_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = claude_agent_stack
    api, session_id = await conversing(stack, uniq, "opens_a_notification_turn.py", keep_running=True)
    await said(api, session_id, "one")
    await event(api, session_id, "turn.ended", count=2)
    play(stack, ENGINE_SCRIPTS / "converses.py")
    await new_engine_life(api, session_id)
    assert await rewind_refused(api, session_id, 2) == NO_POINT.format(2)
    assert recorded_rewind(engine_home(stack, session_id)) is None
    await close(api, session_id)


async def test_a_rewind_to_before_a_turn_behind_a_compaction_is_refused_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq)
    await said(api, session_id, "zero", "/compact", "three")
    home = engine_home(claude_agent_stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, 2) == COMPACTED.format(2)
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)


async def test_a_rewind_while_the_engine_runs_a_turn_of_its_own_is_refused_with_its_text(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(claude_agent_stack, uniq, "begins_echoed_turns.py", keep_running=True)
    await said(api, session_id, "one")
    home = engine_home(claude_agent_stack, session_id)
    before = ledger(home)
    assert await rewind_refused(api, session_id, 1) == RUNNING
    assert (ledger(home), recorded_rewind(home)) == (before, None)
    await close(api, session_id)


async def test_claude_code_s_refusal_of_the_rewind_s_connect_is_the_rewind_s_and_nothing_moves(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await conversing(
        claude_agent_stack, uniq, "refuses_a_rewinds_connect.py", kind_settings=CHECKPOINTS
    )
    await said(api, session_id, "one")
    home = engine_home(claude_agent_stack, session_id)
    before = (ledger(home), conversation(home))
    assert await rewind_refused(api, session_id, 1) == "No conversation found with session ID"
    assert (ledger(home), conversation(home), recorded_rewind(home)) == (*before, None)
    await close(api, session_id)
