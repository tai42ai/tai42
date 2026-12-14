"""The daemon's side of the delivery rule: no frame is lost with a connection, and none is acted on twice.

A numbered up frame is kept until its acknowledgement and presented again on each new connection. A down
frame is taken once by its ``id``, and one sent again is answered with the same reply.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .codec import ProtocolFault, spill_path, split_frame_id, write_down_frame, write_up_frame
from .protocol import (
    AckFrame,
    AskFrame,
    AskRaisedFrame,
    AttachFrame,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FiguresFrame,
    HelloFrame,
    KeptDownFrame,
    RewindResultFrame,
    ShutdownResultFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
    UpFrame,
)

NumberedFrame = (
    EventFrame | AskFrame | CallFrame | EngineTurnFrame | DescribeFrame | FiguresFrame | TurnDoneFrame | FailFrame
)
Acknowledgement = AckFrame | CallResultFrame | DescribeResultFrame | AskRaisedFrame | TurnOpenedFrame
Reply = TakenFrame | RewindResultFrame | ShutdownResultFrame

#: The frames each acknowledgement that names a ``seq`` may answer.
_ANSWERED_BY_SEQ: Final[dict[type, tuple[type, ...]]] = {
    AckFrame: (EventFrame, TurnDoneFrame, FailFrame),
    AskRaisedFrame: (AskFrame,),
    TurnOpenedFrame: (EngineTurnFrame,),
}


@dataclass(frozen=True, kw_only=True, slots=True)
class Acknowledged:
    """An up frame the daemon keeps no more, and the acknowledgement that ended it."""

    frame: NumberedFrame
    by: Acknowledgement


class Delivery:
    """One engine life's frames in flight, over whichever connection is there.

    A connection is the callable that writes to it: it takes a frame's bytes whole and at once, so frames
    reach the holder in the order they are sent. What it raises is the caller's, the frame kept.
    """

    def __init__(self, *, engine_id: str, max_body_bytes: int, workspace: Path) -> None:
        """Start an engine life with nothing sent, nothing taken and no connection."""
        self._engine_id = engine_id
        self._max_body_bytes = max_body_bytes
        self._workspace = workspace
        self._write: Callable[[bytes], None] | None = None
        self._last_seq = 0
        # In ``seq`` order, the order they are presented in.
        self._kept: dict[int, NumberedFrame] = {}
        self._none_kept = asyncio.Event()
        # The workspace-relative paths of the payloads spilled for kept frames.
        self._spilled: set[str] = set()
        # Every down frame taken, by its id; ``None`` while its reply is not given.
        self._replies: dict[str, Reply | None] = {}

    # --- The connection ---------------------------------------------------------------------

    def attach(self, frame: AttachFrame) -> list[Acknowledged]:
        """Drop the kept frames the log answers, each returned with the acknowledgement the log stands for.

        The connection before this one is written to no more, and the new one not before ``present``.
        """
        self.disconnect()
        answers: list[Acknowledgement] = []
        newest = self._seq_of_this_life(frame.acknowledged)
        if newest is not None:
            answers += [
                AckFrame(seq=kept.seq)
                for kept in self._kept.values()
                if isinstance(kept, EventFrame | TurnDoneFrame) and kept.seq <= newest
            ]
        if frame.turn is not None:
            seq = self._seq_of_this_life(frame.turn.frame_id)
            if seq is not None:
                answers.append(TurnOpenedFrame(seq=seq, turn=frame.turn.turn))
        for ask in frame.asks:
            seq = self._seq_of_this_life(ask.frame_id)
            if seq is not None:
                answers.append(AskRaisedFrame(seq=seq, ask_id=ask.ask_id))
        ended = [self._end(answer, read=frame) for answer in answers]
        return [acknowledged for acknowledged in ended if acknowledged is not None]

    def present(self, hello: HelloFrame, write: Callable[[bytes], None]) -> None:
        """Open the connection with ``hello`` and every kept frame, and write to it from here on."""
        self._write = write
        self._transmit(hello)
        for frame in self._kept.values():
            self._transmit(frame)

    def disconnect(self) -> None:
        """Write to the connection no more; what is sent meanwhile is kept for the next one."""
        self._write = None

    # --- Up frames --------------------------------------------------------------------------

    def send[F: NumberedFrame](self, build: Callable[[int], F]) -> F:
        """Send the frame ``build`` makes of its ``seq``, and keep it until its acknowledgement."""
        frame = build(self._last_seq + 1)
        self._last_seq = frame.seq
        self._kept[frame.seq] = frame
        self._none_kept.clear()
        self._transmit(frame)
        return frame

    def acknowledge(self, frame: Acknowledgement) -> Acknowledged | None:
        """Drop the kept frame that ``frame`` answers; ``None`` where that one was answered before.

        A ``turn_done`` takes its turn's ``figures`` with it.
        """
        return self._end(frame, read=frame)

    async def wait_until_acknowledged(self) -> None:
        """Return once no up frame is kept."""
        while self._kept:
            await self._none_kept.wait()

    # --- Down frames ------------------------------------------------------------------------

    def take(self, frame: KeptDownFrame) -> bool:
        """Whether ``frame`` is new, and so the caller's to act on and to ``reply`` to.

        One taken before is answered here with the reply it had, or, where its act still runs, by that
        act's own ``reply``. A new ``turn`` answers the ``engine_turn`` it crossed, which is kept no more.
        """
        if frame.id in self._replies:
            reply = self._replies[frame.id]
            if reply is not None:
                self._transmit(reply)
            return False
        self._replies[frame.id] = None
        if isinstance(frame, TurnFrame):
            for crossed in [kept for kept in self._kept.values() if isinstance(kept, EngineTurnFrame)]:
                self._drop(crossed)
        return True

    def reply(self, reply: Reply) -> None:
        """Answer the taken frame of the reply's ``id``, now and each time it is sent again."""
        self._replies[reply.id] = reply
        self._transmit(reply)

    # --- The frames kept --------------------------------------------------------------------

    def _seq_of_this_life(self, value: str | None) -> int | None:
        if value is None:
            return None
        engine_id, seq = split_frame_id(value)
        return seq if engine_id == self._engine_id else None

    def _end(self, answer: Acknowledgement, *, read: AttachFrame | Acknowledgement) -> Acknowledged | None:
        frame = self._answered(answer, read)
        if frame is None:
            return None
        if isinstance(frame, TurnDoneFrame):
            for kept in list(self._kept.values()):
                if isinstance(kept, FiguresFrame) and kept.turn == frame.turn:
                    self._drop(kept)
        self._drop(frame)
        return Acknowledged(frame=frame, by=answer)

    def _answered(self, answer: Acknowledgement, read: AttachFrame | Acknowledgement) -> NumberedFrame | None:
        if isinstance(answer, CallResultFrame):
            calls = (kept for kept in self._kept.values() if isinstance(kept, CallFrame))
            return next((call for call in calls if call.call_id == answer.call_id), None)
        if isinstance(answer, DescribeResultFrame):
            describes = (kept for kept in self._kept.values() if isinstance(kept, DescribeFrame))
            return next((describe for describe in describes if describe.name == answer.name), None)
        frame = self._kept.get(answer.seq)
        if frame is not None and not isinstance(frame, _ANSWERED_BY_SEQ[type(answer)]):
            # Passed over, the frame would stay kept and whoever waits on its answer would wait for ever.
            fault = f"{answer.type} does not answer frame {answer.seq}, which is {frame.type}"
            raise ProtocolFault(fault, write_down_frame(read))
        return frame

    def _drop(self, frame: NumberedFrame) -> None:
        del self._kept[frame.seq]
        if not self._kept:
            self._none_kept.set()
        if isinstance(frame, EventFrame | AskFrame | CallFrame):
            path = spill_path(frame.turn, frame.seq)
            if path in self._spilled:
                self._spilled.remove(path)
                # The session's own tools reach the workspace: the file may be gone already.
                (self._workspace / path).unlink(missing_ok=True)

    # --- Writing ----------------------------------------------------------------------------

    def _transmit(self, frame: UpFrame) -> None:
        if self._write is not None:
            self._write(write_up_frame(frame, max_body_bytes=self._max_body_bytes, store=self._store_spill))

    def _store_spill(self, path: str, payload: bytes) -> None:
        self._spilled.add(path)
        file = self._workspace / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(payload)
