"""A session turn's row in the runs index: its id, and what it stores of the turn's start."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from tai42_skeleton.runs.store import get_run_index_store


def turn_run_id(session_id: str, number: int) -> str:
    """The id of turn ``number``'s row in the runs index."""
    return f"turn-{session_id}-{number}"


class TurnStart(NamedTuple):
    """What a turn's row stores of its start: the account the turn acts as, and when it started."""

    account: str
    started_at: datetime


async def turn_start(session_id: str, number: int) -> TurnStart:
    """The start of turn ``number`` as its row stores it; a turn whose row stores no account raises."""
    run_id = turn_run_id(session_id, number)
    row = await get_run_index_store().get(run_id)
    if row is None or row.principal is None:
        raise LookupError(f"the runs index stores no account of run {run_id}")
    return TurnStart(row.principal, datetime.fromisoformat(row.started_at))


__all__ = ["TurnStart", "turn_run_id", "turn_start"]
