"""A turn's frames as the vocabulary's events: an ``event`` frame's event, and the turn's one ``usage``."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Final

from pydantic import TypeAdapter, ValidationError
from tai42_contract.agent_kinds import KindEvent, TurnUsage, UsageEvent

from tai42_agents.claude_code.engine.codec import ProtocolFault
from tai42_agents.claude_code.engine.protocol import EventFrame, FiguresFrame

_KIND_EVENT: Final[TypeAdapter[KindEvent]] = TypeAdapter(KindEvent)


def kind_event(frame: EventFrame, frame_id: str) -> KindEvent:
    """The event ``frame`` carries, with ``frame_id``; a ``ProtocolFault`` where the vocabulary refuses it."""
    event = {"event": frame.event.name, "data": frame.event.data}
    try:
        return _KIND_EVENT.validate_python({**event, "frame_id": frame_id})
    except ValidationError as error:
        read = json.dumps(event).encode()
        raise ProtocolFault("an event the vocabulary refuses", read) from error


class TurnFigures:
    """The ``figures`` frames of each turn not yet ended, each held once by its ``seq``, however often presented."""

    def __init__(self) -> None:
        """Hold nothing."""
        self._held: dict[int, dict[int, tuple[FiguresFrame, str]]] = {}

    def hold(self, frame: FiguresFrame, frame_id: str) -> None:
        """Hold ``frame``, of id ``frame_id``, until its turn's end."""
        self._held.setdefault(frame.turn, {})[frame.seq] = (frame, frame_id)

    def usage_at_done(self, turn: int, frame_id: str) -> UsageEvent:
        """The ``usage`` of ``turn``, ended by its ``turn_done`` of id ``frame_id``; its figures are let go."""
        return UsageEvent(data=_summed(frame for frame, _ in self._ended(turn)), frame_id=frame_id)

    def usage_at_end(self, turn: int) -> UsageEvent:
        """The ``usage`` of ``turn``, ended with no ``turn_done``; its figures are let go.

        Its id is the newest figures frame's, the frames it reports; none where the turn has none.
        """
        held = self._ended(turn)
        newest = held[-1][1] if held else None
        return UsageEvent(data=_summed(frame for frame, _ in held), frame_id=newest)

    def _ended(self, turn: int) -> list[tuple[FiguresFrame, str]]:
        held = self._held.pop(turn, {})
        return [held[seq] for seq in sorted(held)]


def _summed(frames: Iterable[FiguresFrame]) -> TurnUsage:
    """Each figure summed over the frames that carry it, ``None`` where none does."""
    frames = list(frames)
    return TurnUsage(
        input_tokens=_sum(frame.input_tokens for frame in frames),
        output_tokens=_sum(frame.output_tokens for frame in frames),
        cost_usd=_sum(frame.cost_usd for frame in frames),
    )


def _sum[Figure: (int, float)](figures: Iterable[Figure | None]) -> Figure | None:
    carried = [figure for figure in figures if figure is not None]
    return sum(carried[1:], carried[0]) if carried else None


__all__ = ["TurnFigures", "kind_event"]
