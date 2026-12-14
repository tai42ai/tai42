"""The file ``turns`` of the engine's home: which message begins each turn of the conversation.

Its lines, in the order written:

- ``<turn> <uuid>``: a turn of the session's, and the uuid of its first message;
- ``unopened <uuid>``: a turn the engine began by itself and the session has not opened, by the same
  uuid. These are the file's last lines: a turn that opens drops the ones before it;
- ``cut <uuid>``, at most one: the conversation was cut before the message of that uuid, a turn the cut
  dropped; ``cut empty`` where nothing precedes that message.

One process writes the file, whole at every change; any process may read it meanwhile.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_FILE_NAME: Final = "turns"


@dataclass(frozen=True)
class _Turn:
    number: int
    first_message: str

    def __str__(self) -> str:
        return f"{self.number} {self.first_message}"


@dataclass(frozen=True)
class _Unopened:
    first_message: str

    def __str__(self) -> str:
        return f"unopened {self.first_message}"


@dataclass(frozen=True)
class Cut:
    """Where the conversation was cut: before ``dropped_message``, or to nothing at all where it is ``None``."""

    dropped_message: str | None

    def __str__(self) -> str:
        """The cut's line."""
        return f"cut {self.dropped_message or 'empty'}"


type _Line = _Turn | _Unopened | Cut


def _read_line(text: str) -> _Line:
    match text.split(" "):
        case ["cut", "empty"]:
            return Cut(None)
        case ["cut", uuid] if uuid:
            return Cut(uuid)
        case ["unopened", uuid] if uuid:
            return _Unopened(uuid)
        case [turn, uuid] if uuid and turn.isascii() and turn.isdigit():
            return _Turn(int(turn), uuid)
    raise ValueError(f"not a line of the turns ledger: {text!r}")


@dataclass(frozen=True)
class RecordedTurns:
    """What the ledger held at one read."""

    lines: tuple[_Line, ...]

    def first_message(self, turn: int) -> str | None:
        """The uuid of the turn's first message; ``None`` where the turn has no line."""
        return next(
            (line.first_message for line in self.lines if isinstance(line, _Turn) and line.number == turn), None
        )

    @property
    def unopened(self) -> tuple[str, ...]:
        """The first message of each turn the session has not opened, the earliest first."""
        return tuple(line.first_message for line in self.lines if isinstance(line, _Unopened))

    @property
    def cut(self) -> Cut | None:
        """The cut that stands, where one does."""
        return next((line for line in self.lines if isinstance(line, Cut)), None)


class TurnsLedger:
    """The ledger of one engine home.

    Each change is one write of the file, and none where the change leaves every line as it is. A change
    that raises before its write is in place leaves the file as it was.
    """

    def __init__(self, engine_home: Path) -> None:
        """Name the home whose ledger this is; nothing is read or written yet."""
        self._path = engine_home / _FILE_NAME

    def read(self) -> RecordedTurns:
        """What the file holds now; no line where there is no file.

        Raises:
            ValueError: the file holds what is no line of the ledger.
        """
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return RecordedTurns(())
        return RecordedTurns(tuple(_read_line(line) for line in text.splitlines()))

    def record_sent_turn(self, turn: int, message: str) -> None:
        """Record a platform turn at the send of its message, which drops every unopened line.

        A turn that has its line already, from ``take_unopened``, keeps it: that message came first.
        """
        recorded = self.read()
        if recorded.first_message(turn) is None:
            kept = (line for line in recorded.lines if not isinstance(line, _Unopened))
            self._write(recorded, (*kept, _Turn(turn, message)))

    def record_unopened(self, message: str) -> None:
        """Record a turn the engine began by itself, at the message it showed first."""
        recorded = self.read()
        self._write(recorded, (*recorded.lines, _Unopened(message)))

    def open_unopened(self, turn: int, message: str) -> None:
        """Give the unopened turn beginning at ``message`` its number, and drop the unopened lines before it.

        Where a reset has emptied the ledger since, that line is gone and the ones standing came after it:
        nothing changes.
        """
        recorded = self.read()
        opened = _Unopened(message)
        if opened in recorded.lines:
            at = recorded.lines.index(opened)
            before = (line for line in recorded.lines[:at] if not isinstance(line, _Unopened))
            self._write(recorded, (*before, _Turn(turn, message), *recorded.lines[at + 1 :]))

    def take_unopened(self, turn: int, message: str) -> None:
        """Make every unopened turn part of a platform turn that begins at ``message``, the first one held.

        That line takes the number and every other unopened line is dropped. Where a reset has emptied the
        ledger since, the platform turn gets no line here.
        """
        recorded = self.read()
        taken = _Unopened(message)
        lines = (_Turn(turn, message) if line == taken else line for line in recorded.lines)
        self._write(recorded, (line for line in lines if not isinstance(line, _Unopened)))

    def drop_unopened(self, messages: Collection[str]) -> None:
        """Drop the unopened lines of ``messages``, for a turn that opens with no line of its own.

        They are the ones that stood when the turn's first frame was read; one written since stays.
        """
        recorded = self.read()
        kept = (line for line in recorded.lines if not (isinstance(line, _Unopened) and line.first_message in messages))
        self._write(recorded, kept)

    def cut_before(self, turn: int, *, to_empty: bool) -> None:
        """Keep the turns before ``turn`` alone, and record the cut in place of an earlier one.

        ``to_empty`` says that nothing precedes the turn's message in the conversation.

        Raises:
            ValueError: the turn has no line.
        """
        recorded = self.read()
        dropped = recorded.first_message(turn)
        if dropped is None:
            raise ValueError(f"turn {turn} has no line in the turns ledger")
        kept = (line for line in recorded.lines if isinstance(line, _Turn) and line.number < turn)
        self._write(recorded, (*kept, Cut(None if to_empty else dropped)))

    def drop_cut(self) -> None:
        """Drop the cut's line; every other line stays."""
        recorded = self.read()
        self._write(recorded, (line for line in recorded.lines if not isinstance(line, Cut)))

    def empty(self) -> None:
        """Drop every line: the conversation they name has ended."""
        self._write(self.read(), ())

    def _write(self, recorded: RecordedTurns, lines: Iterable[_Line]) -> None:
        written = tuple(lines)
        if written == recorded.lines:
            return
        sibling = self._path.with_name(f"{_FILE_NAME}.new")
        with sibling.open("w", encoding="utf-8") as file:
            file.writelines(f"{line}\n" for line in written)
            file.flush()
            # On the disk before the rename, or a lost machine could leave the name on an empty file.
            os.fsync(file.fileno())
        sibling.replace(self._path)
        directory = os.open(self._path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
