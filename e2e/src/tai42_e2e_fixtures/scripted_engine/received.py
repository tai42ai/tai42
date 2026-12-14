"""What the holder sent, held until the case's script asks for it."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from engine.protocol import (
    AckFrame,
    AnswerFrame,
    AskRaisedFrame,
    AttachFrame,
    CallResultFrame,
    CredentialsFrame,
    DescribeResultFrame,
    DownFrame,
    EngineTurnFrame,
    InterruptFrame,
    RewindFrame,
    ShutdownFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)

from tai42_e2e_fixtures.scripted_engine.delivery import Answer, Delivery


class ReceivedFrames:
    """Takes each down frame as the daemon does, and hands it to whoever waits for it.

    Made inside the daemon's event loop.
    """

    def __init__(self, delivery: Delivery) -> None:
        """Start a life with nothing received and no turn open."""
        self._delivery = delivery
        #: The number of the turn open at the daemon: from its frame, or its opening, to its ``turn_done``'s answer.
        self.open_turn: int | None = None
        #: Whether a turn was taken in this life: before one, no conversation is served.
        self.took_a_turn = False
        self.turns: asyncio.Queue[TurnFrame] = asyncio.Queue()
        self.rewinds: asyncio.Queue[RewindFrame] = asyncio.Queue()
        self.credentials: asyncio.Queue[CredentialsFrame] = asyncio.Queue()
        self.interrupts: defaultdict[int, asyncio.Event] = defaultdict(asyncio.Event)
        self.answers: defaultdict[str, asyncio.Future[AnswerFrame]] = defaultdict(asyncio.Future)
        self.shutdowns: list[ShutdownFrame] = []
        self.shutdown_asked = asyncio.Event()
        self._answered: dict[int, asyncio.Future[Any]] = {}
        self._frame_dropped = asyncio.Event()

    def attach(self, frame: AttachFrame) -> None:
        """Read what the log holds of this life."""
        for answer in self._delivery.answers_of(frame):
            self._end(answer)

    def receive(self, frame: DownFrame) -> None:
        """Read one frame of a connection, past its first."""
        match frame:
            case AckFrame() | CallResultFrame() | DescribeResultFrame() | AskRaisedFrame() | TurnOpenedFrame():
                self._end(frame)
            case TurnFrame() | CredentialsFrame() | InterruptFrame() | AnswerFrame():
                if self._delivery.take(frame):
                    self._hand(frame)
                    self._delivery.taken(frame)
            case RewindFrame():
                if self._delivery.take(frame):
                    self.rewinds.put_nowait(frame)
            case ShutdownFrame():
                if self._delivery.take(frame):
                    self.shutdowns.append(frame)
                    self.shutdown_asked.set()
            case _:
                raise NotImplementedError(f"a scripted engine plays no {frame.type} frame on a connection")

    async def answer_to(self, seq: int) -> Any:
        """The answer the frame of ``seq`` gets; ``None`` for an ``engine_turn`` a ``turn`` crossed."""
        return await self._answered.setdefault(seq, asyncio.get_running_loop().create_future())

    async def wait_until_all_answered(self) -> None:
        """Return once no up frame is kept."""
        while not self._delivery.nothing_kept:
            self._frame_dropped.clear()
            await self._frame_dropped.wait()

    def _hand(self, frame: TurnFrame | CredentialsFrame | InterruptFrame | AnswerFrame) -> None:
        match frame:
            case TurnFrame():
                for crossed in self._delivery.kept(EngineTurnFrame):
                    self._delivery.discard(crossed)
                    self._settle(crossed.seq, None)
                self.open_turn = frame.turn
                self.took_a_turn = True
                self.turns.put_nowait(frame)
            case CredentialsFrame():
                self.credentials.put_nowait(frame)
            case InterruptFrame():
                self.interrupts[frame.turn].set()
            case AnswerFrame():
                # A next holder hands an answer again under an id of its own.
                if not self.answers[frame.ask_id].done():
                    self.answers[frame.ask_id].set_result(frame)

    def _end(self, answer: Answer) -> None:
        frame = self._delivery.drop(answer)
        if frame is None:
            return
        if isinstance(frame, TurnDoneFrame) and frame.turn == self.open_turn:
            self.open_turn = None
        if isinstance(answer, TurnOpenedFrame) and isinstance(answer.turn, int):
            self.open_turn = answer.turn
        self._settle(frame.seq, answer)

    def _settle(self, seq: int, answer: Answer | None) -> None:
        self._answered.setdefault(seq, asyncio.get_running_loop().create_future()).set_result(answer)
        self._frame_dropped.set()
