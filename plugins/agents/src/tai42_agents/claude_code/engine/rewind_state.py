"""How far a rewind got: the record of the newest rewind begun, read with the line its turn has or no longer has."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .commands import RewindState
from .rewind_record import RecordedRewind, RewindRecord
from .turns_ledger import TurnsLedger


@dataclass(frozen=True)
class RewindProgress:
    """A rewind to before one turn, as the engine's home holds it."""

    recorded: RecordedRewind | None
    """The record of that rewind, where it was begun and neither a later rewind nor a turn came after it."""

    message: str | None
    """The turn's first message, while the turn's line stands."""

    @property
    def state(self) -> RewindState:
        """How far it got: the turns ledger is its last write, so a record whose turn has no line is a rewind done."""
        if self.recorded is None:
            return RewindState.NONE
        if self.message is not None:
            return RewindState.PENDING
        return RewindState.DONE_WITH_FILES if self.recorded.files_restored else RewindState.DONE_WITHOUT_FILES


def read_rewind_progress(record: RewindRecord, turns: TurnsLedger, turn: int) -> RewindProgress:
    """Read how far the rewind to before ``turn`` got.

    Raises:
        ValueError: the record or the ledger holds what is no record of it.
    """
    recorded, ledger = record.read(), turns.read()
    if recorded is not None and (recorded.turn != turn or recorded.was_followed(ledger)):
        recorded = None
    return RewindProgress(recorded, ledger.first_message(turn))


def rewind_state(engine_home: Path, turn: int) -> RewindState:
    """How far a rewind to before ``turn`` got, read from the engine's home once its engine has ended."""
    return read_rewind_progress(RewindRecord(engine_home), TurnsLedger(engine_home), turn).state
