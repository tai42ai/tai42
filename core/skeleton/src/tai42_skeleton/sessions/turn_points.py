"""A turn of the conversation as it stands: one the session ran that no later rewind dropped.

The log is of record: a rewind to ``m`` drops from the conversation every turn from ``m`` on that
started before it, and those turns stay in the log as history.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tai42_skeleton.sessions.log import LoggedEvent


def dropped_by_rewind(events: Sequence[LoggedEvent], turn: int) -> int | None:
    """The point of the rewind that dropped ``turn``, or ``None`` where no rewind did."""
    started_seq: int | None = None
    for event in events:
        if event.event == "turn.started" and event.turn == turn:
            started_seq = event.seq
    if started_seq is None:
        return None
    for event in events:
        point = event.data.get("turn") if event.event == "session.rewound" else None
        if isinstance(point, int) and event.seq is not None and event.seq > started_seq and point <= turn:
            return point
    return None


def turns_ran(events: Sequence[LoggedEvent]) -> set[int]:
    """The numbers of every turn the session ran."""
    return {event.turn for event in events if event.event == "turn.started"}


@dataclass(frozen=True, slots=True)
class TurnPointRefusal:
    """Why ``turn`` names no point of the conversation: ``missing`` a turn never run, else one a rewind dropped."""

    missing: bool
    text: str


def turn_point_refusal(events: Sequence[LoggedEvent], session_id: str, turn: int) -> TurnPointRefusal | None:
    """The refusal of a fork's or a rewind's point before ``turn``, or ``None`` where the conversation holds it."""
    if turn not in turns_ran(events):
        return TurnPointRefusal(missing=True, text=f"session {session_id} has no turn {turn}")
    point = dropped_by_rewind(events, turn)
    if point is not None:
        return TurnPointRefusal(
            missing=False, text=f"turn {turn} is not in the conversation: dropped by the rewind to {point}"
        )
    return None


__all__ = ["TurnPointRefusal", "dropped_by_rewind", "turn_point_refusal", "turns_ran"]
