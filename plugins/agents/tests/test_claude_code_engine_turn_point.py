"""The point before a turn: where it stands, and each text that says there is none."""

from __future__ import annotations

import pytest

from tai42_agents.claude_code.engine.transcript import Transcript
from tai42_agents.claude_code.engine.turn_point import NoTurnPointError, find_turn_point

MESSAGE = "11111111-1111-4111-8111-111111111111"
BEFORE = "22222222-2222-4222-8222-222222222222"


def holding_the_turn(*, parent: str | None, chain: frozenset[str] = frozenset()) -> Transcript:
    return Transcript(({"type": "user", "uuid": MESSAGE, "parentUuid": parent},), chain)


def test_the_point_is_the_entry_before_the_turn() -> None:
    assert find_turn_point(2, MESSAGE, holding_the_turn(parent=BEFORE, chain=frozenset({BEFORE}))) == BEFORE


def test_nothing_before_the_turn_is_no_point() -> None:
    assert find_turn_point(1, MESSAGE, holding_the_turn(parent=None)) is None


@pytest.mark.parametrize(
    ("message", "transcript", "text"),
    [
        (
            None,
            holding_the_turn(parent=None),
            "turn 3 has no point in the engine's conversation: the conversation was cleared since, or Claude Code "
            "showed the kind no message of it; name another turn",
        ),
        (MESSAGE, Transcript((), frozenset()), "the transcript holds no message of turn 3"),
        (
            MESSAGE,
            holding_the_turn(parent=BEFORE, chain=frozenset({MESSAGE})),
            "turn 3 has no point in the conversation Claude Code resumes: it is before a compaction, which keeps only "
            "its summary, or its message was never answered; name another turn",
        ),
    ],
    ids=["no line", "no entry", "off the chain"],
)
def test_a_turn_without_a_point_is_refused(message: str | None, transcript: Transcript, text: str) -> None:
    with pytest.raises(NoTurnPointError) as refusal:
        find_turn_point(3, message, transcript)
    assert str(refusal.value) == text
