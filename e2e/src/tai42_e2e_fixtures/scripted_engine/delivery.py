"""The frames in flight over one engine's life, kept through the end of any connection."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

from engine.codec import spill_path, split_frame_id, write_up_frame
from engine.protocol import (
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
    KeptUpFrame,
    TakenFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
    UpFrame,
)

NumberedFrame = (
    EventFrame | AskFrame | CallFrame | EngineTurnFrame | DescribeFrame | FiguresFrame | TurnDoneFrame | FailFrame
)
Answer = AckFrame | CallResultFrame | DescribeResultFrame | AskRaisedFrame | TurnOpenedFrame

#: The frames each answer that names a ``seq`` may answer.
_ANSWERED: Final[dict[type, tuple[type, ...]]] = {
    AckFrame: (EventFrame, TurnDoneFrame, FailFrame),
    AskRaisedFrame: (AskFrame,),
    TurnOpenedFrame: (EngineTurnFrame,),
}


class Delivery:
    """Keeps each numbered up frame until it is answered, and takes each down frame once."""

    def __init__(self, *, engine_id: str, max_body_bytes: int, workspace: Path) -> None:
        """Start a life with nothing sent and no connection."""
        self._engine_id = engine_id
        self._max_body_bytes = max_body_bytes
        self._workspace = workspace
        self._write: Callable[[bytes], None] | None = None
        self._last_seq = 0
        self._kept: dict[int, NumberedFrame] = {}
        self._spilled: set[str] = set()
        self._replies: dict[str, UpFrame | None] = {}

    # --- The connection ---------------------------------------------------------------------

    def open(self, hello: HelloFrame, write: Callable[[bytes], None]) -> None:
        """Write to a new connection from here on: ``hello``, then every frame still kept."""
        self._write = write
        self.write(hello)
        for frame in self._kept.values():
            self.write(frame)

    def close(self) -> None:
        """Write to the connection no more."""
        self._write = None

    def write(self, frame: UpFrame) -> None:
        """Write the frame where a connection is there."""
        if self._write is not None:
            self._write(self.encode(frame))

    def encode(self, frame: UpFrame) -> bytes:
        """The frame's bytes, its payload spilled where it passes the bound."""
        return write_up_frame(frame, max_body_bytes=self._max_body_bytes, store=self._store)

    # --- Up frames --------------------------------------------------------------------------

    def send[F: NumberedFrame](self, build: Callable[[int], F]) -> F:
        """Send the frame ``build`` makes of the next ``seq``, kept until it is answered."""
        self._last_seq += 1
        frame = build(self._last_seq)
        self._kept[frame.seq] = frame
        self.write(frame)
        return frame

    def kept[F: KeptUpFrame](self, kind: type[F]) -> list[F]:
        """The frames of one type still kept."""
        return [frame for frame in self._kept.values() if isinstance(frame, kind)]

    @property
    def nothing_kept(self) -> bool:
        """Whether every frame sent was answered."""
        return not self._kept

    def answers_of(self, attach: AttachFrame) -> list[Answer]:
        """What the log already holds of this life, as the answers it stands for."""
        answers: list[Answer] = []
        newest = self._seq(attach.acknowledged)
        answers += [AckFrame(seq=frame.seq) for frame in self._logged() if frame.seq <= newest]
        if attach.turn is not None and (seq := self._seq(attach.turn.frame_id)):
            answers.append(TurnOpenedFrame(seq=seq, turn=attach.turn.turn))
        answers += [
            AskRaisedFrame(seq=seq, ask_id=ask.ask_id) for ask in attach.asks if (seq := self._seq(ask.frame_id))
        ]
        return answers

    def drop(self, answer: Answer) -> KeptUpFrame | None:
        """Keep the frame ``answer`` answers no more; ``None`` where it was answered before.

        An answer no such frame takes raises: the holder that gave it broke the protocol.
        """
        if isinstance(answer, CallResultFrame):
            frames = [call for call in self.kept(CallFrame) if call.call_id == answer.call_id]
        elif isinstance(answer, DescribeResultFrame):
            frames = [describe for describe in self.kept(DescribeFrame) if describe.name == answer.name]
        else:
            frames = [frame for frame in self.kept(KeptUpFrame) if frame.seq == answer.seq]
            if not 0 < answer.seq <= self._last_seq:
                raise ValueError(f"{answer.type} answers frame {answer.seq}, which was never sent")
            if frames and not isinstance(frames[0], _ANSWERED[type(answer)]):
                raise ValueError(f"{answer.type} does not answer frame {answer.seq}, a {type(frames[0]).__name__}")
        if not frames:
            return None
        frame = frames[0]
        if isinstance(frame, TurnDoneFrame):
            for figures in self.kept(FiguresFrame):
                if figures.turn == frame.turn:
                    self.discard(figures)
        self.discard(frame)
        return frame

    def discard(self, frame: KeptUpFrame) -> None:
        """Keep ``frame`` no more, its spilled file gone with it."""
        del self._kept[frame.seq]
        turn = getattr(frame, "turn", None)
        if turn is not None and (path := spill_path(turn, frame.seq)) in self._spilled:
            self._spilled.remove(path)
            (self._workspace / path).unlink()

    # --- Down frames ------------------------------------------------------------------------

    def take(self, frame: KeptDownFrame) -> bool:
        """Whether ``frame`` is new; one taken before is given its reply again, where it has one."""
        if frame.id not in self._replies:
            self._replies[frame.id] = None
            return True
        reply = self._replies[frame.id]
        if reply is not None:
            self.write(reply)
        return False

    def taken(self, frame: KeptDownFrame) -> None:
        """Reply that the frame was taken."""
        self.reply(frame, TakenFrame(id=frame.id))

    def reply(self, frame: KeptDownFrame, reply: UpFrame) -> None:
        """Reply to the frame, now and each time it is sent again."""
        self._replies[frame.id] = reply
        self.write(reply)

    # --- The life's own facts ---------------------------------------------------------------

    def _logged(self) -> list[EventFrame | TurnDoneFrame]:
        return [*self.kept(EventFrame), *self.kept(TurnDoneFrame)]

    def _seq(self, frame_id: str | None) -> int:
        """The frame's ``seq`` where this life sent it, else 0, which no frame has."""
        if frame_id is None:
            return 0
        engine_id, seq = split_frame_id(frame_id)
        return seq if engine_id == self._engine_id else 0

    def _store(self, path: str, payload: bytes) -> None:
        self._spilled.add(path)
        file = self._workspace / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(payload)
