"""How far a rewind got, read from the engine's home once its engine has ended."""

from __future__ import annotations

from pathlib import Path

from .commands import RewindState
from .rewind_record import RewindRecord
from .turns_ledger import TurnsLedger


def rewind_state(engine_home: Path, turn: int) -> RewindState:
    """How far a rewind to before ``turn`` got."""
    recorded = RewindRecord(engine_home).read()
    if recorded is None or recorded.turn != turn:
        return RewindState.NONE
    if TurnsLedger(engine_home).read().first_message(turn) is not None:
        return RewindState.PENDING
    return RewindState.DONE_WITH_FILES if recorded.files_restored else RewindState.DONE_WITHOUT_FILES
