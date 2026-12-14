"""Where a rewind's cut leaves the conversation, until Claude Code has gone on from it."""

from __future__ import annotations

from dataclasses import dataclass

from .transcript import Transcript, point_before


@dataclass(frozen=True)
class CutPoint:
    """The cut of one conversation, as its transcript shows it."""

    is_spent: bool
    """Whether the conversation has gone on from the cut, so that its end is past it."""

    entry: str | None
    """The uuid of the entry the cut left the conversation at; ``None`` where nothing precedes the dropped message."""


def find_cut_point(dropped_message: str, transcript: Transcript) -> CutPoint | None:
    """The cut before ``dropped_message``; ``None`` where the transcript holds no entry of that message."""
    dropped = transcript.turn_entry(dropped_message)
    if dropped is None:
        return None
    return CutPoint(is_spent=dropped["uuid"] not in transcript.chain, entry=point_before(dropped))
