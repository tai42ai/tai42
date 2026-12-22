"""Where the conversation stood before a turn of the session's, for an act that goes back there."""

from __future__ import annotations

from dataclasses import dataclass

from .conversation_end import read_conversation_chain, read_conversation_end, read_cut_rows
from .transcript import Transcript


@dataclass(frozen=True)
class TurnPoint:
    """A turn's entry in the transcript, and where the conversation stood before it."""

    message: str
    """The uuid the turn's first message was sent with."""

    entry: str
    """The uuid of the turn's entry: the message's own row, or the attachment that took it in."""

    point: str | None
    """The uuid of the entry before it; ``None`` where nothing precedes it."""


class NoTurnPointError(Exception):
    """The conversation as it stands has no point before the turn; the text is the one a person reads."""


def find_turn_point(turn: int, first_message: str | None, transcript: Transcript) -> TurnPoint:
    """The turn's entry, and the entry before it.

    Args:
        turn: The turn's number, as the person knows it.
        first_message: The uuid the turns ledger holds for it, ``None`` where it has no line.
        transcript: The conversation's transcript as it stands.

    Raises:
        NoTurnPointError: The turn has no line or no entry, or its point is off the chain of the conversation
            a resume loads: dropped by a cut, or left behind by a compaction.
    """
    if first_message is None:
        raise NoTurnPointError(
            f"turn {turn} has no point in the engine's conversation: the conversation was cleared since, or "
            "Claude Code showed the kind no message of it; name another turn"
        )
    entry = transcript.turn_entry(first_message)
    if entry is None:
        raise NoTurnPointError(f"the transcript holds no message of turn {turn}")
    point = transcript.point_before(entry)
    if point is not None and point not in read_conversation_chain(transcript, read_conversation_end(transcript)):
        if point in read_cut_rows(transcript):
            raise NoTurnPointError(
                f"turn {turn} has no point in the conversation Claude Code resumes: a rewind dropped it; "
                "name another turn"
            )
        raise NoTurnPointError(
            f"turn {turn} has no point in the conversation Claude Code resumes: it is before a compaction, which "
            "keeps only its summary and the last messages before it; name another turn"
        )
    return TurnPoint(first_message, entry["uuid"], point)
