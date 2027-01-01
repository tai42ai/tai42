"""A hold on the holder's side: its relays, the input's turn, each frame of the engine handed on, the turns' ends.

The frames are handed on in the order read. An ``event`` of the input's turn is acknowledged once the platform asked
the turn's iterator for the next event, so the log holds every event acknowledged; one of the engine's own turn once
that turn's runtime wrote it; one of a work once the work's runtime, bound at its first frame and kept for the hold's
life, wrote it. A turn's figures are held until its end. One turn is open at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from tai42_contract.agent_kinds import (
    AcknowledgedTurn,
    AskAnswered,
    AskOutcome,
    AskWithdrawn,
    EngineState,
    ErrorEvent,
    KindEvent,
    KindFailure,
    ResolvedAttachment,
    ResolvedInput,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
    WorkRuntime,
)

from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    AnswerFrame,
    Attachment,
    EngineTurnFrame,
    EventFrame,
    FiguresFrame,
    InterruptFrame,
    ReachTool,
    TurnDoneFrame,
    TurnFrame,
    TurnInput,
    UnseenLine,
)
from tai42_agents.claude_code.kind.delivery import (
    Delivery,
    DeliveryEndedError,
    HoldDroppedError,
    KeptFrame,
)
from tai42_agents.claude_code.kind.engine_requests import EngineRequests, RequestFrame
from tai42_agents.claude_code.kind.engine_turns import EngineTurns
from tai42_agents.claude_code.kind.home import SessionHome
from tai42_agents.claude_code.kind.turn_events import TurnFigures, kind_event

logger = logging.getLogger(__name__)

TurnFrameOfHold = EventFrame | FiguresFrame | TurnDoneFrame | RequestFrame | EngineTurnFrame


@dataclass
class _Handed:
    """An event handed to the turn's iterator; ``taken`` is set once the platform asked for the next one."""

    event: KindEvent
    taken: asyncio.Future[None]
    last: bool

    def take(self) -> None:
        """The event is given or dropped; a reading that was cancelled waits on it no more."""
        if not self.taken.done():
            self.taken.set_result(None)


class _InputTurn:
    """The events of an input's turn, from the frames read to the turn's iterator, and whether its frame went out."""

    def __init__(self, number: int, *, frame_out: bool) -> None:
        self.number = number
        self._handed: asyncio.Queue[_Handed] = asyncio.Queue()
        self._closed = False
        # Set once the turn's last event was handed: its engine, or the relays' end, ended it.
        self._over = asyncio.Event()
        # Whether the engine was sent the turn: unset while its frame is built and posted.
        self._frame_out: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        if frame_out:
            self._frame_out.set_result(True)

    def sent(self) -> None:
        """The turn's frame went out."""
        if not self._frame_out.done():
            self._frame_out.set_result(True)

    def let_go(self) -> None:
        """No frame of the turn goes out from now: a frame not sent is sent never."""
        if not self._frame_out.done():
            self._frame_out.set_result(False)

    @property
    def runs(self) -> bool:
        """Whether the engine was sent the turn and nothing has ended it."""
        return self._frame_out.done() and self._frame_out.result() and not self._over.is_set()

    async def wait_over(self, delivery: Delivery) -> None:
        """Wait until the turn is ended; the hold's end raises ``DeliveryEndedError``."""
        await _within_relays(delivery, self._over.wait())

    async def wait_frame_out(self) -> bool:
        """Wait until the turn's frame went out or the turn was let go first; whether it went out."""
        return await asyncio.shield(self._frame_out)

    def hand(self, event: KindEvent, *, last: bool = False) -> asyncio.Future[None]:
        """Give the iterator ``event``; what is returned is set once it was taken, or the iterator closed."""
        if last:
            self._over.set()
        taken = asyncio.get_running_loop().create_future()
        if self._closed:
            taken.set_result(None)
        else:
            self._handed.put_nowait(_Handed(event, taken, last))
        return taken

    async def events(self, delivery: Delivery) -> AsyncGenerator[KindEvent]:
        """Each event handed, to the turn's last; the hold's end raises ``DeliveryEndedError``."""
        handed: _Handed | None = None
        try:
            while True:
                handed = await self._next(delivery)
                yield handed.event
                handed.take()
                if handed.last:
                    return
        finally:
            # Closed with an event in hand, the event is dropped with the iterator.
            if handed is not None:
                handed.take()
            self._close()

    async def _next(self, delivery: Delivery) -> _Handed:
        if not self._handed.empty():
            return self._handed.get_nowait()
        return await _within_relays(delivery, self._handed.get())

    def _close(self) -> None:
        """Take nothing more: what waits on an event not taken goes on, the event dropped with the iterator."""
        self._closed = True
        while not self._handed.empty():
            self._handed.get_nowait().take()


async def _within_relays[T](delivery: Delivery, awaited: Coroutine[Any, Any, T]) -> T:
    """What ``awaited`` gives; an end of the relays that is reported to no act raises ``DeliveryEndedError``."""
    getting = asyncio.ensure_future(awaited)
    # A reported end ends the open turn itself.
    ending = asyncio.ensure_future(delivery.wait_unreported_end())
    try:
        await asyncio.wait([getting, ending], return_when=asyncio.FIRST_COMPLETED)
        if getting.done():
            return getting.result()
        unreported = ending.result()
        if unreported is not None:
            raise DeliveryEndedError(unreported)
        return await getting
    finally:
        getting.cancel()
        ending.cancel()


@dataclass
class _LeftTurn:
    """A turn the engine runs and the platform does not hold; ``over`` is set at the engine's end of it."""

    number: int
    over: asyncio.Event = field(default_factory=asyncio.Event)


class Hold:
    """One hold of the kind: its delivery, its turns, and what it binds for them for the hold's life."""

    def __init__(self, delivery: Delivery) -> None:
        """Hold no turn and bind nothing."""
        #: The relays the hold's frames go and come through.
        self.delivery = delivery
        #: The session's home, read once through each sandbox handle of the hold.
        self.session_home = SessionHome()
        self._figures = TurnFigures()
        self._requests = EngineRequests(
            delivery, runtime_of_turn=self._runtime_of_turn, runtime_of_work=self._runtime_of_work
        )
        self._input: _InputTurn | None = None
        self._taken_up: int | None = None
        self._left: _LeftTurn | None = None
        self._engine = EngineTurns(delivery, self._figures)
        self._works: dict[str, WorkRuntime] = {}
        self._forgetting: asyncio.Task[None] | None = None

    async def take_up(self, rt: SessionRuntime, turn: AcknowledgedTurn | None) -> None:
        """Before ``attach``'s join, take up the turn the log holds open, whose frames the join may read at once.

        An input's turn is gone on with by its ``turn`` call, which sends no ``turn`` frame; an engine's own turn
        through the runtime ``open_turn`` returns for its frame.
        """
        self._taken_up = None
        if turn is None:
            return
        if turn.frame_id is None:
            self._taken_up = turn.turn
        else:
            await self._engine.take_up(rt, turn.frame_id)

    def attached(self, state: EngineState, turn: AcknowledgedTurn | None) -> None:
        """After ``attach``'s join: a turn taken up that the engine does not run is let go."""
        if state == "mid_turn":
            self._forget_engine_turns_at_relays_end()
        else:
            self.not_attached(turn)

    def not_attached(self, turn: AcknowledgedTurn | None) -> None:
        """Let go of the turn taken up for an ``attach`` that joined no engine running it."""
        if turn is not None:
            self._taken_up = None
            self._engine.let_go(turn.turn)

    # --- The members ------------------------------------------------------------------------

    async def run(self, rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        """Run the input's turn, or go on with the one taken up: its events to its ``usage``.

        Closed before that, it returns once the engine ended the turn too: the engine runs one at a time.
        """
        if not self.delivery.is_open:
            raise RuntimeError("the engine's relay is not open")
        turn = self._input_turn(turn_input.turn)
        new = turn is None
        if turn is None:
            # Open before any wait: the relays' end and a stop read the open turn, and the engine's frames of the turn
            # may be read before ``post`` returns.
            turn = self._input = _InputTurn(turn_input.turn, frame_out=False)
        try:
            if new:
                frame = await _turn_frame(rt, turn_input)
                # A turn the relays' end ended while its frame was built is sent never: the end gave it its events.
                if await self.delivery.post(frame, wanted=lambda: self._input is turn and self.delivery.is_open):
                    turn.sent()
            async with contextlib.aclosing(turn.events(self.delivery)) as events:
                async for event in events:
                    yield event
        finally:
            try:
                if turn.runs and self.delivery.is_open and not rt.hold_ended:
                    # The platform ended the turn and none of its calls.
                    await self._requests.end_turn_calls(turn.number)
                    await self.interrupt()
                    await turn.wait_over(self.delivery)
            finally:
                self._ended(turn)

    async def interrupt(self) -> None:
        """Stop the running turn once its frame went out and each of its calls is answered.

        Nothing where no turn runs, or where the turn ended before its frame went out.
        """
        turn = self._input
        if turn is not None and not await turn.wait_frame_out():
            return
        number = self._engine.open_number() if turn is None else turn.number
        if number is None or not self.delivery.is_open:
            return
        await self._stop(number)

    async def stop_left_turn(self, number: int) -> None:
        """Stop turn ``number``, which the engine runs and the platform does not hold, and wait for its end there.

        An end of the relays ends the wait; the hold's raises ``DeliveryEndedError``.
        """
        left = self._left = _LeftTurn(number)
        try:
            await self._stop(number)
            await _within_relays(self.delivery, left.over.wait())
        finally:
            self._left = None

    async def _stop(self, number: int) -> None:
        await self._requests.wait_turn_calls_answered(number)
        await self._request(InterruptFrame(id=uuid4().hex, turn=number))

    async def answer(self, ask_id: str, outcome: AskOutcome) -> None:
        """Hand the engine an ask's end once it knows every ask raised; nothing where its engine ended."""
        if not self.delivery.is_open:
            return
        await self._requests.wait_asks_answered()
        await self._request(_answer_frame(ask_id, outcome))

    async def _request(self, frame: KeptFrame) -> None:
        """Send ``frame`` and wait until the engine took it; an end of the engine's life ends the wait."""
        try:
            await self.delivery.request(frame)
        except DeliveryEndedError as ended:
            if isinstance(ended.cause, HoldDroppedError):
                raise

    # --- The engine's frames ----------------------------------------------------------------

    async def act(self, rt: SessionRuntime, frame: TurnFrameOfHold, frame_id: str) -> None:
        """Hand ``frame``, of id ``frame_id``, to what it is of; an ``event`` returns once the log holds it."""
        if isinstance(frame, EventFrame):
            await self._event(rt, frame, frame_id)
        elif isinstance(frame, FiguresFrame):
            self._figures.hold(frame)
        elif isinstance(frame, TurnDoneFrame):
            await self._turn_done(rt, frame, frame_id)
        elif isinstance(frame, EngineTurnFrame):
            self._engine.open(rt, frame, frame_id)
            self._forget_engine_turns_at_relays_end()
        else:
            self._requests.start(rt, frame, frame_id)

    async def _event(self, rt: SessionRuntime, frame: EventFrame, frame_id: str) -> None:
        event = kind_event(frame, frame_id)
        if frame.work_id is not ABSENT:
            try:
                work = self._runtime_of_work(rt, frame.work_id)
            except RuntimeRefused as refused:
                # Nothing of the platform's can carry the refusal, and an event not acknowledged comes again.
                logger.warning("session %s: %s dropped: %s", rt.session.id, frame_id, refused)
                return
            await work.emit(event)
            return
        turn = self._input_turn(frame.turn)
        if turn is not None:
            await turn.hand(event)
        elif not await self._engine.emit(frame.turn, event):
            logger.warning("session %s: %s dropped: turn %s is not running", rt.session.id, frame_id, frame.turn)

    async def _turn_done(self, rt: SessionRuntime, frame: TurnDoneFrame, frame_id: str) -> None:
        usage = self._figures.usage_at_done(frame.turn, frame_id)
        turn = self._input_turn(frame.turn)
        if turn is not None:
            await turn.hand(usage, last=True)
        elif self._left is not None and self._left.number == frame.turn:
            self._left.over.set()
        elif not await self._engine.done(frame, usage):
            logger.warning("session %s: %s dropped: turn %s is not running", rt.session.id, frame_id, frame.turn)

    def _input_turn(self, number: int) -> _InputTurn | None:
        """The input's turn ``number``, where it runs or is the one taken up."""
        if self._input is None and number == self._taken_up:
            # The engine runs the turn taken up: its frame went out with an earlier holder.
            self._input = _InputTurn(number, frame_out=True)
        if self._input is not None and self._input.number == number:
            return self._input
        return None

    def _ended(self, turn: _InputTurn) -> None:
        """Let ``turn`` go: no frame read after is its, and its own goes out no more."""
        turn.let_go()
        self.delivery.drop_turn(turn.number)
        if self._input is turn:
            self._input = None
        if self._taken_up == turn.number:
            self._taken_up = None

    def _runtime_of_turn(self, rt: SessionRuntime, turn: int) -> SessionRuntime | TurnRuntime | None:
        if self._input_turn(turn) is not None:
            return rt
        return self._engine.runtime(turn)

    def _runtime_of_work(self, rt: SessionRuntime, work_id: str) -> WorkRuntime:
        """The work's runtime, bound at its first frame; a work closed since is refused through it by the platform."""
        work = self._works.get(work_id)
        if work is None:
            work = self._works[work_id] = rt.work(work_id)
        return work

    def _forget_engine_turns_at_relays_end(self) -> None:
        if self.delivery.is_open and (self._forgetting is None or self._forgetting.done()):
            self._forgetting = asyncio.create_task(self._forget_engine_turns())

    async def _forget_engine_turns(self) -> None:
        # A reported end ends the open turn itself.
        if await self.delivery.wait_unreported_end() is not None:
            self._engine.forget()

    # --- The relays' end --------------------------------------------------------------------

    async def end_open_turn(self, code: str | None = None, message: str = "") -> bool:
        """End the open turn at the end of the relays: the ``error`` it fails by where ``code`` is given, its ``usage``.

        Its calls are answered ended. Whether a turn was open.
        """
        if self._left is not None:
            self._left.over.set()
        error = None if code is None else _error(code, message, fails_turn=True)
        turn = self._input
        if turn is not None:
            self._ended(turn)
            if error is not None:
                turn.hand(error)
            turn.hand(self._figures.usage_at_end(turn.number), last=True)
            await self._requests.end_turn_calls(turn.number)
            return True
        number = self._engine.open_number()
        if number is None:
            return False
        # Before the writes of the turn's end: the engine may be joined again while they run.
        await self._requests.end_turn_calls(number)
        await self._engine.end(number, error, self._figures.usage_at_end(number))
        return True

    async def tell_open_turn(self, code: str, message: str) -> bool:
        """Give the open turn the ``error`` of a failure it goes on after; whether a turn was open."""
        if self._input is not None:
            self._input.hand(_error(code, message, fails_turn=False))
            return True
        number = self._engine.open_number()
        return number is not None and await self._engine.emit(number, _error(code, message, fails_turn=False))


async def _turn_frame(rt: SessionRuntime, turn_input: ResolvedInput) -> TurnFrame:
    """The ``turn`` frame of a new input: its unseen lines, text and files, and the reach as the bridge lists it."""
    unseen = [
        UnseenLine(role=line.role, content=line.content, attachments=_frame_attachments(line.attachments))
        for line in turn_input.unseen
    ]
    reach = [ReachTool(name=tool.name, description=tool.description) for tool in await rt.bridge.list()]
    return TurnFrame(
        id=uuid4().hex,
        turn=turn_input.turn,
        input=TurnInput(text=turn_input.text, attachments=_frame_attachments(turn_input.attachments), unseen=unseen),
        reach=reach,
    )


def _frame_attachments(attachments: list[ResolvedAttachment]) -> list[Attachment]:
    """Each file of the input or of a line as the engine's frames name it."""
    return [_frame_attachment(attachment) for attachment in attachments]


def _frame_attachment(attachment: ResolvedAttachment) -> Attachment:
    converted, conversion_error = attachment.converted, attachment.conversion_error
    return Attachment(
        path=attachment.path,
        media_type=attachment.media_type,
        kind=attachment.kind.value,
        converted=ABSENT if converted is None else _frame_attachment(converted),
        conversion_error=ABSENT if conversion_error is None else conversion_error,
    )


def _answer_frame(ask_id: str, outcome: AskOutcome) -> AnswerFrame:
    if isinstance(outcome, AskAnswered):
        return AnswerFrame(id=uuid4().hex, ask_id=ask_id, outcome="answered", answer=outcome.answer.answer)
    if isinstance(outcome, AskWithdrawn):
        return AnswerFrame(id=uuid4().hex, ask_id=ask_id, outcome="withdrawn", cause=outcome.cause)
    return AnswerFrame(id=uuid4().hex, ask_id=ask_id, outcome="expired")


def _error(code: str, message: str, *, fails_turn: bool) -> ErrorEvent:
    """An ``error`` of a failure that came from no frame."""
    return ErrorEvent(data=KindFailure(code=code, message=message, fails_turn=fails_turn))


__all__ = ["Hold", "TurnFrameOfHold"]
