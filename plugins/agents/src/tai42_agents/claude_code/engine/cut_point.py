"""Where a standing cut leaves the conversation's end, for a resume and a copy alike."""

from __future__ import annotations

from dataclasses import dataclass

from .transcript import Transcript, point_before
from .turns_ledger import Cut


@dataclass(frozen=True)
class Cleared:
    """Nothing is left of the conversation."""


@dataclass(frozen=True)
class EndsAt:
    """The conversation ends at the entry the cut left it at."""

    entry: str


@dataclass(frozen=True)
class AsItStands:
    """No cut sets the conversation's end."""

    is_cut_spent: bool
    """Whether the conversation went on from a cut, which sets its end no more."""


type ConversationEnd = Cleared | EndsAt | AsItStands


def read_conversation_end(cut: Cut | None, transcript: Transcript) -> ConversationEnd:
    """Where ``cut`` leaves the conversation ``transcript`` holds.

    A cut whose message the transcript holds no entry of sets no end: Claude Code wrote nothing of that message.
    """
    if cut is None:
        return AsItStands(is_cut_spent=False)
    if cut.dropped_message is None:
        return Cleared()
    dropped = transcript.turn_entry(cut.dropped_message)
    if dropped is None:
        return AsItStands(is_cut_spent=False)
    if dropped["uuid"] not in transcript.chain:
        return AsItStands(is_cut_spent=True)
    entry = point_before(dropped)
    return Cleared() if entry is None else EndsAt(entry)
