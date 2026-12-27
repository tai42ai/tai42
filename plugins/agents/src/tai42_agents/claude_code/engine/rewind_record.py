"""The file ``last-rewind`` of the engine's home: the newest rewind begun, and how far its files got.

Its first line is ``<turn> <files_restored> <newest_turn>``, whether that rewind restores the files and the
newest turn there was at its begin, written before anything moves; its second, ``files``, says that the files'
part is over.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from .file_replacement import replace_file
from .turns_ledger import RecordedTurns, TurnsLedger

_FILE_NAME: Final = "last-rewind"
_FILES_DONE: Final = "files"


@dataclass(frozen=True)
class RecordedRewind:
    """The rewind the record names."""

    turn: int
    files_restored: bool
    newest_turn: int
    files_done: bool

    def was_followed(self, turns: RecordedTurns) -> bool:
        """Whether a turn of ``turns`` came after the rewind began: a turn's number is never given twice."""
        return turns.newest_turn is not None and turns.newest_turn > self.newest_turn


class RewindRecord:
    """The record of one engine home."""

    def __init__(self, engine_home: Path) -> None:
        """Name the home whose record this is; nothing is read or written yet."""
        self._path = engine_home / _FILE_NAME
        self._turns = TurnsLedger(engine_home)

    def read(self) -> RecordedRewind | None:
        """The rewind the record names; ``None`` where there is no record.

        Raises:
            ValueError: the file holds what is no record.
        """
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        match [line.split(" ") for line in text.splitlines()]:
            case [[turn, ("true" | "false") as restored, newest], *rest] if _is_number(turn) and _is_number(newest):
                if rest in ([], [[_FILES_DONE]]):
                    return RecordedRewind(int(turn), restored == "true", int(newest), bool(rest))
        raise ValueError(f"not a record of a rewind: {text!r}")

    def begin(self, turn: int, *, files_restored: bool) -> RecordedRewind:
        """Record a rewind about to begin, in place of the one that stood."""
        newest = self._turns.read().newest_turn
        return self._write(RecordedRewind(turn, files_restored, turn if newest is None else newest, files_done=False))

    def end_files(self, rewind: RecordedRewind) -> RecordedRewind:
        """Record that the files' part of ``rewind`` is over."""
        return self._write(replace(rewind, files_done=True))

    def remove(self) -> None:
        """Drop the record, where one stands."""
        self._path.unlink(missing_ok=True)

    def _write(self, rewind: RecordedRewind) -> RecordedRewind:
        lines = [f"{rewind.turn} {'true' if rewind.files_restored else 'false'} {rewind.newest_turn}"]
        if rewind.files_done:
            lines.append(_FILES_DONE)
        content = "".join(f"{line}\n" for line in lines)
        replace_file(self._path, content.encode(), sibling_suffix=".new", mode=0o644)
        return rewind


def _is_number(text: str) -> bool:
    return text.isascii() and text.isdigit()
