"""A turn of the conversation as it stands: one the session ran that no later rewind dropped.

The log is of record: a rewind to ``m`` drops from the conversation every turn from ``m`` on that
started before it, and those turns stay in the log as history.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_skeleton.sessions.log import newest_event, rewind_dropping


@dataclass(frozen=True, slots=True)
class TurnPointRefusal:
    """Why ``turn`` names no point of the conversation: ``missing`` a turn never run, else one a rewind dropped."""

    missing: bool
    text: str


async def turn_point_refusal(session_id: str, turn: int) -> TurnPointRefusal | None:
    """The refusal of a fork's or a rewind's point before ``turn``, or ``None`` where the conversation holds it."""
    started = await newest_event(session_id, "turn.started", turn=turn)
    if started is None:
        return TurnPointRefusal(missing=True, text=f"session {session_id} has no turn {turn}")
    rewound = await rewind_dropping(started)
    if rewound is not None:
        return TurnPointRefusal(
            missing=False,
            text=f"turn {turn} is not in the conversation: dropped by the rewind to {rewound.data['turn']}",
        )
    return None


__all__ = ["TurnPointRefusal", "turn_point_refusal"]
