"""The turns the engine originates in one hold: each opened through the platform, its runtime kept while it runs.

An ``engine_turn`` is opened beside the reading and answered with the turn's number or, where the runtime refuses it
(``RuntimeRefused``), the refusal's text, and nothing else is done of it. An open the hold's end cuts (``HoldEnded``)
is answered nothing. A turn that opened once its engine's relays had ended is ended at once. A turn the platform
ended before the engine read its number is refused to the engine.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.agent_kinds import (
    EngineOrigin,
    ErrorEvent,
    KindEvent,
    KindFailure,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
    UsageEvent,
)

from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import ABSENT, EngineTurnFrame, TurnDoneFrame, TurnOpenedFrame
from tai42_agents.claude_code.kind.delivery import Delivery
from tai42_agents.claude_code.kind.turn_events import TurnFigures


@dataclass(frozen=True)
class _Open:
    """A turn that runs; ``asked`` is its ``engine_turn``'s ``seq`` and id, ``None`` where the log answered it."""

    runtime: TurnRuntime
    asked: tuple[int, str] | None


class EngineTurns:
    """The engine's turns of one hold: each one's runtime from its open to its end."""

    def __init__(self, delivery: Delivery, figures: TurnFigures) -> None:
        """Hold no turn; ``figures`` holds what each turn used."""
        self._delivery = delivery
        self._figures = figures
        self._running: dict[int, _Open] = {}

    def open(self, rt: SessionRuntime, frame: EngineTurnFrame, frame_id: str) -> None:
        """Open the turn ``frame`` asks for beside the reading of frames, and answer it when the open ends."""
        self._delivery.act_beside(frame_id, self._open(rt, frame, frame_id))

    async def _open(self, rt: SessionRuntime, frame: EngineTurnFrame, frame_id: str) -> None:
        try:
            turn = await rt.open_turn(EngineOrigin(kind=frame.kind), frame_id)
        except RuntimeRefused as refused:
            await self._delivery.answer(frame_id, TurnOpenedFrame(seq=frame.seq, error=str(refused)))
            return
        self._running[turn.turn] = _Open(turn, (frame.seq, frame_id))
        if self._delivery.is_waited_for(frame_id):
            await self._delivery.answer(frame_id, TurnOpenedFrame(seq=frame.seq, turn=turn.turn))
        else:
            # The relays' end found no turn to end.
            await self.end(turn.turn, None, self._figures.usage_at_end(turn.turn))

    async def take_up(self, rt: SessionRuntime, frame_id: str) -> None:
        """Bind the turn the log holds open for the ``engine_turn`` of ``frame_id``, as ``open_turn`` returns it."""
        # The origin is the open's alone: the platform answers a frame it opened a turn for from its log.
        turn = await rt.open_turn(EngineOrigin(kind=None), frame_id)
        self._running[turn.turn] = _Open(turn, None)

    def let_go(self, number: int) -> None:
        """Let go of the engine's turn ``number``, which runs no more."""
        self._running.pop(number, None)

    def forget(self) -> None:
        """Let go of every turn: the relays they were read from have ended."""
        self._running.clear()

    def runtime(self, number: int) -> TurnRuntime | None:
        """The runtime of the engine's turn ``number`` while it runs."""
        turn = self._running.get(number)
        return None if turn is None else turn.runtime

    def open_number(self) -> int | None:
        """The number of the engine's turn that runs, ``None`` where none does."""
        return next(iter(self._running), None)

    async def emit(self, number: int, event: KindEvent) -> bool:
        """Write ``event`` of the engine's turn ``number``; whether that turn runs."""
        turn = self.runtime(number)
        if turn is None:
            return False
        await turn.emit(event)
        return True

    async def done(self, frame: TurnDoneFrame, usage: UsageEvent) -> bool:
        """End the engine's turn of ``frame`` after its ``usage``, with the origin kind it names; whether it ran.

        Where the runtime refuses that origin kind, the turn ends with none, the refusal an ``error`` that fails
        nothing: the engine had ended the turn already.
        """
        turn = self.runtime(frame.turn)
        if turn is None:
            return False
        del self._running[frame.turn]
        await turn.emit(usage)
        try:
            await turn.end(None if frame.origin_kind is ABSENT else frame.origin_kind)
        except RuntimeRefused as refused:
            await turn.emit(ErrorEvent(data=KindFailure(code=ErrorCode.ENGINE_PROTOCOL, message=str(refused))))
            await turn.end()
        return True

    async def end(self, number: int, error: ErrorEvent | None, usage: UsageEvent) -> None:
        """End the engine's turn ``number`` with no ``turn_done``: its ``error`` where one is given, then ``usage``.

        An engine that has not read the turn's number is refused it.
        """
        turn = self._running.pop(number)
        if turn.asked is not None:
            # Before the platform's writes: the engine may be joined again while they run.
            seq, frame_id = turn.asked
            await self._delivery.answer(frame_id, TurnOpenedFrame(seq=seq, error=f"turn {number} ended"))
        if error is not None:
            await turn.runtime.emit(error)
        await turn.runtime.emit(usage)
        await turn.runtime.end()


__all__ = ["EngineTurns"]
