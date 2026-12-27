"""The daemon's side of the delivery rule: no frame is lost with a connection, and none is acted on twice.

A numbered up frame is kept until its acknowledgement and presented on each new connection whose holder
does not have it yet. A down frame is taken once by its ``id``, and one sent again is answered with the same reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import UnionType
from typing import Final, Literal, NoReturn, overload

from .codec import SPILL_FRAMES, SPILL_ROOT, ProtocolFault, spill_path, split_frame_id, write_down_frame, write_up_frame
from .failure_text import failure_at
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


class SpillBlockedError(Exception):
    """An entry of the workspace's own stands where the engine spills; the text names it and the way out."""

    def __init__(self, entry: Path) -> None:
        """The failure at ``entry``, the workspace's own."""
        super().__init__(
            f"{entry} is the workspace's own, a link or another file, and the engine spills nothing through it; "
            "removing it from the workspace lets the engine spill there again"
        )


def remove_left_spills(workspace: Path) -> None:
    """Remove every file an engine life that ended left for the frames it kept, which no holder reads any more.

    Only directories of the engine's own are removed: a link or another file on their way is the workspace's,
    and stays as it is.
    """
    try:
        outbox = _open_spill_directory(workspace, [SPILL_ROOT], make=False)
        if outbox is None:
            return
        try:
            with _naming(workspace / SPILL_ROOT):
                turns = os.listdir(outbox)
        finally:
            os.close(outbox)
        for turn in turns:
            _remove_frames(workspace, turn)
    except OSError as error:
        raise SpillRemovalError(failure_at(error, error.filename)) from error


def _remove_frames(workspace: Path, turn: str) -> None:
    directory = _open_spill_directory(workspace, [SPILL_ROOT, turn], make=False)
    if directory is None:
        return
    at = workspace / SPILL_ROOT / turn

    def refuse(_: object, path: str, error: BaseException) -> NoReturn:
        raise SpillRemovalError(failure_at(error, at / path)) from error

    try:
        if _holds_own(directory, SPILL_FRAMES, stat.S_ISDIR, at / SPILL_FRAMES):
            shutil.rmtree(SPILL_FRAMES, dir_fd=directory, onexc=refuse)
    finally:
        os.close(directory)


# --- The spill namespace ------------------------------------------------------------------
# The workspace is written by the session and the person too: each level is reached from the one above
# it, and a link is never followed.

_LEVEL: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SPILL: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _create_spill(workspace: Path, path: str) -> int:
    """The descriptor of the spill at ``path``, a new file for writing, its directories made where missing.

    Any entry already at ``path`` is the workspace's own, and raises ``SpillBlockedError``.
    """
    *levels, name = path.split("/")
    directory = _open_spill_directory(workspace, levels, make=True)
    try:
        with _naming(workspace / path):
            try:
                return os.open(name, _SPILL, 0o666, dir_fd=directory)
            except FileExistsError as error:
                raise SpillBlockedError(workspace / path) from error
    finally:
        os.close(directory)


def _spill_is_there(workspace: Path, path: str) -> bool:
    *levels, name = path.split("/")
    directory = _open_spill_directory(workspace, levels, make=False)
    if directory is None:
        return False
    try:
        return _holds_own(directory, name, stat.S_ISREG, workspace / path)
    finally:
        os.close(directory)


def _remove_spill_file(workspace: Path, path: str) -> None:
    """Remove the spill at ``path`` where it is there; a link in its place goes, never what it leads to."""
    *levels, name = path.split("/")
    directory = _open_spill_directory(workspace, levels, make=False)
    if directory is None:
        return
    try:
        with _naming(workspace / path):
            os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        return
    finally:
        os.close(directory)


@overload
def _open_spill_directory(workspace: Path, levels: list[str], *, make: Literal[True]) -> int: ...
@overload
def _open_spill_directory(workspace: Path, levels: list[str], *, make: Literal[False]) -> int | None: ...
def _open_spill_directory(workspace: Path, levels: list[str], *, make: bool) -> int | None:
    """The descriptor of the directory ``levels`` lead to from the workspace, each level one of the engine's own.

    A level that is missing, or the workspace's own (a link or another file), gives ``None``, and so does a
    missing workspace; with ``make``, a missing level is made, one of the workspace's raises ``SpillBlockedError``,
    and a missing workspace raises.
    """
    missing: tuple[type[OSError], ...] = () if make else (FileNotFoundError,)
    directory: int | None = None
    with _naming(workspace):
        try:
            directory = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except missing:
            return None
    try:
        for depth, name in enumerate(levels, 1):
            at = workspace.joinpath(*levels[:depth])
            with _naming(at):
                if make:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(name, dir_fd=directory)
                try:
                    level = os.open(name, _LEVEL, dir_fd=directory)
                except NotADirectoryError as error:
                    if make:
                        raise SpillBlockedError(at) from error
                    return None
                except missing:
                    return None
            os.close(directory)
            directory = level
        found, directory = directory, None
        return found
    finally:
        if directory is not None:
            os.close(directory)


def _holds_own(directory: int, name: str, kind: Callable[[int], bool], entry: Path) -> bool:
    """Whether ``name`` in ``directory``, the workspace's ``entry``, is there and of ``kind``, never through a link."""
    try:
        with _naming(entry):
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    return kind(mode)


@contextlib.contextmanager
def _naming(path: Path) -> Iterator[None]:
    """Have an ``OSError`` of the block name ``path``: a step relative to a directory names only its last part."""
    try:
        yield
    except OSError as error:
        error.filename = str(path)
        raise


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
        # The ids, by ``seq``, of the kept frames the ``attach`` said its holder has, which are not presented to it.
        self._held: dict[int, str] = {}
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
        self._held = {seq: held for held in frame.held if (seq := self._seq_of_this_life(held)) in self._kept}
        return [acknowledged for acknowledged in ended if acknowledged is not None]

    def unanswered(self) -> list[str]:
        """The ids of the frames the ``attach`` named as held that are still kept, for the ``hello`` after it."""
        return list(self._held.values())

    def present(self, hello: HelloFrame, write: Callable[[bytes], None]) -> None:
        """Open the connection with ``hello`` and every kept frame its holder has not, and write to it from here on.

        What this raises leaves every frame kept and the holder without one it is owed: the engine's end.
        """
        self._write = write
        write(self.bytes_of(hello))
        for seq, frame in self._kept.items():
            if seq in self._held:
                continue
            path = _spill_path(frame)
            if path is not None and path in self._spilled and not _spill_is_there(self._workspace, path):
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
        self._drop_every(EngineTurnFrame)

    def drop_requests(self) -> None:
        """Keep no unanswered request of Claude Code's: it has ended, and nothing waits for an answer."""
        self._drop_every(EngineTurnFrame | CallFrame | DescribeFrame | AskFrame)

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

    def _drop_every(self, kind: type | UnionType) -> None:
        for frame in [kept for kept in self._kept.values() if isinstance(kept, kind)]:
            self._drop(frame)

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
            _remove_spill_file(self._workspace, path)

    # --- Writing ----------------------------------------------------------------------------

    def bytes_of(self, frame: UpFrame) -> bytes:
        """The frame's bytes as this engine life writes them, its payload spilled where it passes the bound."""
        return write_up_frame(frame, max_body_bytes=self._max_body_bytes, store=self._store_spill)

    def _write_reply(self, reply: Reply) -> None:
        if self._write is not None:
            self._write(self.bytes_of(reply))

    def _store_spill(self, path: str, payload: bytes) -> None:
        file = _create_spill(self._workspace, path)
        self._spilled.add(path)
        try:
            written = memoryview(payload)
            while written:
                written = written[os.write(file, written) :]
        finally:
            os.close(file)


def _spill_path(frame: NumberedFrame) -> str | None:
    """Where the frame's payload is, where it is spilled; ``None`` for a frame that has none."""
    return spill_path(frame.turn, frame.seq) if isinstance(frame, EventFrame | AskFrame | CallFrame) else None
