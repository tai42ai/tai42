"""A session turn's row in the runs index: its id, and the account it stores the turn acts as."""

from __future__ import annotations

from tai42_skeleton.runs.store import get_run_index_store


def turn_run_id(session_id: str, number: int) -> str:
    """The id of turn ``number``'s row in the runs index."""
    return f"turn-{session_id}-{number}"


async def turn_account(session_id: str, number: int) -> str:
    """The account turn ``number`` was started as, as its row stores it; one whose row stores none raises."""
    run_id = turn_run_id(session_id, number)
    row = await get_run_index_store().get(run_id)
    if row is None or row.principal is None:
        raise LookupError(f"the runs index stores no account of run {run_id}")
    return row.principal


__all__ = ["turn_account", "turn_run_id"]
