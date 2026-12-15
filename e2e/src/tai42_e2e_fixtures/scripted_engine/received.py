"""What the holder sent, held until the case's script asks for it: the scripted engine's ``FrameHandler``."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from engine.delivery import Acknowledged, Delivery
from engine.protocol import (
    AnswerFrame,
    CredentialsFrame,
    InterruptFrame,
    KeptDownFrame,
    RewindFrame,
    ShutdownFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)


class ReceivedFrames:
    """Acts on each frame the engine's socket hands it, and hands it to whoever waits for it.

    Made inside the daemon's event loop.
    """

    def __init__(self, delivery: Delivery, *, take_shutdown: Callable[[ShutdownFrame], None]) -> None:
        """Start a life with nothing received and no turn open; ``take_shutdown`` is the engine's shutdown's."""
        self._delivery = delivery
        self._take_shutdown = take_shutdown
        #: The number of the turn open at the daemon: from its frame, or its opening, to its ``turn_done``'s answer.
        self.open_turn_number: int | None = None
        #: Whether a turn was taken in this life: before one, no conversation is served.
        self.took_a_turn = False
        self.turns: asyncio.Queue[TurnFrame] = asyncio.Queue()
        self.rewinds: asyncio.Queue[RewindFrame] = asyncio.Queue()
        self.credentials: asyncio.Queue[CredentialsFrame] = asyncio.Queue()
        self.interrupts: defaultdict[int, asyncio.Event] = defaultdict(asyncio.Event)
        self.answers: defaultdict[str, asyncio.Future[AnswerFrame]] = defaultdict(asyncio.Future)
        self.shutdowns: list[ShutdownFrame] = []
        self._answered: dict[int, asyncio.Future[Any]] = {}
        # The ``seq`` of each ``engine_turn`` sent and not answered.
        self._engine_turns: set[int] = set()

    # --- The engine socket's handler ---------------------------------------------------------

    def open_turn(self) -> int | None:
        """The turn open at the daemon, for the ``hello`` after an ``attach``."""
        return self.open_turn_number

    def acknowledged(self, acknowledged: Acknowledged) -> None:
        """Settle what waits on the answered frame."""
        frame, answer = acknowledged.frame, acknowledged.by
        if isinstance(frame, TurnDoneFrame) and frame.turn == self.open_turn_number:
            self.open_turn_number = None
        if isinstance(answer, TurnOpenedFrame) and isinstance(answer.turn, int):
            self.open_turn_number = answer.turn
        self._engine_turns.discard(frame.seq)
        self._settle(frame.seq, answer)

    def take(self, frame: KeptDownFrame) -> None:
        """Hand a new frame on; a ``shutdown`` and a ``rewind`` are answered at their end, every other one here."""
        match frame:
            case ShutdownFrame():
                self.shutdowns.append(frame)
                self._take_shutdown(frame)
                return
            case RewindFrame():
                self.rewinds.put_nowait(frame)
                return
            case TurnFrame():
                self._open(frame)
            case CredentialsFrame():
                self.credentials.put_nowait(frame)
            case InterruptFrame():
                self.interrupts[frame.turn].set()
            case AnswerFrame():
                # A next holder hands an answer again under an id of its own.
                if not self.answers[frame.ask_id].done():
                    self.answers[frame.ask_id].set_result(frame)
        self._delivery.reply(TakenFrame(id=frame.id))

    # --- What the script waits on ------------------------------------------------------------

    async def answer_to(self, seq: int) -> Any:
        """The answer the frame of ``seq`` gets."""
        return await self._answered.setdefault(seq, asyncio.get_running_loop().create_future())

    async def engine_turn_answer(self, seq: int) -> TurnOpenedFrame | None:
        """The answer the ``engine_turn`` of ``seq`` gets; ``None`` where a ``turn`` crossed it."""
        self._engine_turns.add(seq)
        return await self.answer_to(seq)

    def _open(self, frame: TurnFrame) -> None:
        if self._engine_turns:
            self._delivery.drop_engine_turn()
            for crossed in self._engine_turns:
                self._settle(crossed, None)
            self._engine_turns.clear()
        self.open_turn_number = frame.turn
        self.took_a_turn = True
        self.turns.put_nowait(frame)

    def _settle(self, seq: int, answer: object) -> None:
        self._answered.setdefault(seq, asyncio.get_running_loop().create_future()).set_result(answer)
