"""Where the conversation stood before a turn of the session's, for an act that goes back there."""

from __future__ import annotations

from .transcript import Transcript, point_before


class NoTurnPointError(Exception):
    """The conversation as it stands has no point before the turn; the text is the one a person reads."""


def find_turn_point(turn: int, first_message: str | None, transcript: Transcript) -> str | None:
    """The uuid of the entry before the turn; ``None`` where nothing precedes it.

    Args:
        turn: The turn's number, as the person knows it.
        first_message: The uuid the turns ledger holds for it, ``None`` where it has no line.
        transcript: The conversation's transcript as it stands.

    Raises:
        NoTurnPointError: The turn has no line or no entry, or its point is off the conversation's chain.
    """
    if first_message is None:
        raise NoTurnPointError(
            f"turn {turn} has no point in the engine's conversation: the conversation was cleared since, or "
            "Claude Code showed the kind no message of it; name another turn"
        )
    entry = transcript.turn_entry(first_message)
    if entry is None:
        raise NoTurnPointError(f"the transcript holds no message of turn {turn}")
    point = point_before(entry)
    if point is not None and point not in transcript.chain:
        raise NoTurnPointError(
            f"turn {turn} has no point in the conversation Claude Code resumes: it is before a compaction, which "
            "keeps only its summary, or its message was never answered; name another turn"
        )
    return point
