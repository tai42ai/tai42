"""The daemon's side of the delivery rule: no frame is lost with a connection, and none is acted on twice.

A numbered up frame is kept until its acknowledgement and presented again on each new connection. A down
frame is taken once by its ``id``, and one sent again is answered with the same reply.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

from .codec import SPILL_FRAMES, SPILL_ROOT, ProtocolFault, spill_path, split_frame_id, write_down_frame, write_up_frame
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


class SpillRemovalError(Exception):
    """A file an engine life that ended spilled cannot be removed; the text names the cause and the path."""


def remove_left_spills(workspace: Path) -> None:
    """Remove every file an engine life that ended left for the frames it kept, which no holder reads any more.

    Only directories of the engine's own are removed: a link or another file on their way is the workspace's,
    and stays as it is.
    """
    try:
        for frames in _left_spill_directories(workspace / SPILL_ROOT):
            shutil.rmtree(frames, onexc=_refuse_removal)
    except OSError as error:
        _refuse_removal(None, error.filename, error)


def _left_spill_directories(outbox: Path) -> list[Path]:
    if not _is_directory(outbox):
        return []
    return [
        turn / SPILL_FRAMES for turn in outbox.iterdir() if _is_directory(turn) and _is_directory(turn / SPILL_FRAMES)
    ]


def _is_directory(path: Path) -> bool:
    """Whether ``path`` is a directory itself, not a link to one."""
    return not path.is_symlink() and path.is_dir()


def _refuse_removal(_: object, path: object, error: BaseException) -> NoReturn:
    raise SpillRemovalError(f"{type(error).__name__}: {error} at {path}") from error


class Delivery:
    """One engine life's frames in flight, over whichever connection is there.

    A connection is the callable that writes to it: it takes a frame's bytes whole and at once, so frames
    reach the holder in the order they are sent, or raises having taken none of them. One whose other end is
    gone raises nothing: its reader sees the end.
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
        # Each kept frame's bytes, by its ``seq``: what could be written once needs no second encoding.
        self._bytes: dict[int, bytes] = {}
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
        """Open the connection with ``hello`` and every kept frame, and write to it from here on.

        What this raises leaves every frame kept and the holder without one it is owed: the engine's end.
        """
        self._write = write
        write(self.bytes_of(hello))
        for seq, frame in self._kept.items():
            path = _spill_path(frame)
            if path is not None and path in self._spilled and not (self._workspace / path).exists():
                # The session's own tools reach the workspace, and the holder reads the file once more.
                self.bytes_of(frame)
            write(self._bytes[seq])

    def disconnect(self) -> None:
        """Write to the connection no more; what is sent meanwhile is kept for the next one."""
        self._write = None

    # --- Up frames --------------------------------------------------------------------------

    def send[F: NumberedFrame](self, build: Callable[[int], F]) -> F:
        """Send the frame ``build`` makes of its ``seq``, and keep it until its acknowledgement.

        Once this returns, the holder reads the frame, on this connection or a later one. Where it raises,
        the holder never does: nothing of the frame is left.
        """
        frame = build(self._last_seq + 1)
        try:
            data = self.bytes_of(frame)
            if self._write is not None:
                self._write(data)
        except Exception:
            self._remove_spill(frame)
            raise
        self._last_seq = frame.seq
        self._kept[frame.seq] = frame
        self._bytes[frame.seq] = data
        self._none_kept.clear()
        return frame

    def acknowledge(self, frame: Acknowledgement) -> Acknowledged | None:
        """Drop the kept frame that ``frame`` answers; ``None`` where that one was answered before.

        A ``turn_done`` takes its turn's ``figures`` with it.
        """
        return self._end(frame, read=frame)

    def drop_engine_turn(self) -> None:
        """Keep the unanswered ``engine_turn``, where there is one, no more: its turn is never opened by that frame."""
        for frame in [kept for kept in self._kept.values() if isinstance(kept, EngineTurnFrame)]:
            self._drop(frame)

    async def wait_until_acknowledged(self) -> None:
        """Return once no up frame is kept."""
        while self._kept:
            await self._none_kept.wait()

    # --- Down frames ------------------------------------------------------------------------

    def take(self, frame: KeptDownFrame) -> bool:
        """Whether ``frame`` is new, and so the caller's to act on and to ``reply`` to.

        One taken before is answered here with the reply it had, or, where its act still runs, by that
        act's own ``reply``.
        """
        if frame.id in self._replies:
            reply = self._replies[frame.id]
            if reply is not None:
                self._write_reply(reply)
            return False
        self._replies[frame.id] = None
        return True

    def reply(self, reply: Reply) -> None:
        """Answer the taken frame of the reply's ``id``, now and each time it is sent again."""
        self._replies[reply.id] = reply
        self._write_reply(reply)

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
        del self._bytes[frame.seq]
        if not self._kept:
            self._none_kept.set()
        self._remove_spill(frame)

    def _remove_spill(self, frame: NumberedFrame) -> None:
        path = _spill_path(frame)
        if path is not None and path in self._spilled:
            self._spilled.remove(path)
            # The session's own tools reach the workspace: the file may be gone already.
            (self._workspace / path).unlink(missing_ok=True)

    # --- Writing ----------------------------------------------------------------------------

    def bytes_of(self, frame: UpFrame) -> bytes:
        """The frame's bytes as this engine life writes them, its payload spilled where it passes the bound."""
        return write_up_frame(frame, max_body_bytes=self._max_body_bytes, store=self._store_spill)

    def _write_reply(self, reply: Reply) -> None:
        if self._write is not None:
            self._write(self.bytes_of(reply))

    def _store_spill(self, path: str, payload: bytes) -> None:
        file = self._workspace / path
        file.parent.mkdir(parents=True, exist_ok=True)
        self._spilled.add(path)
        file.write_bytes(payload)


def _spill_path(frame: NumberedFrame) -> str | None:
    """Where the frame's payload is, where it is spilled; ``None`` for a frame that has none."""
    return spill_path(frame.turn, frame.seq) if isinstance(frame, EventFrame | AskFrame | CallFrame) else None
