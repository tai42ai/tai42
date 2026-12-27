"""A session as its reader reaches and reads it: the one reach rule, the state as read, the compute, the usage.

A session is personal: every act is its owner's, and a restricted key of the owner reaches the
sessions it opened alone; any other session answers ``404 session <id> is not yours or does not
exist``. The state every reader reads is the ended predicate's.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.access_control.user import restricted_identity
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.compute import ledger_info
from tai42_skeleton.sessions.ended import state_read
from tai42_skeleton.sessions.store import read_record


def not_yours(session_id: str) -> NotFoundError:
    """The refusal of a session the caller does not reach."""
    return NotFoundError(f"session {session_id} is not yours or does not exist")


def caller() -> str:
    """The acting principal every session act acts as."""
    principal = acting_principal()
    if principal is None:
        raise NotFoundError("no principal is bound to this request")
    return principal


async def reached_session(session_id: str, *, delivering: bool = False) -> SessionRecord:
    """The caller's session ``session_id``; a restricted key reaches its own, or any of its principal's to deliver."""
    record = await read_record(session_id)
    if record is None or record.owner != caller():
        raise not_yours(session_id)
    key = restricted_identity()
    if key is not None and not delivering and record.key != key:
        raise not_yours(session_id)
    return record


async def session_view(record: SessionRecord) -> dict[str, Any]:
    """The record as a reader reads it: its state through the ended predicate, its compute at the ledger."""
    view = record.model_dump(mode="json")
    view["state"] = state_read(record, datetime.now(UTC))
    info = await ledger_info(record.sandbox_session_id) if tai42_app.sandboxes.sandbox is not None else None
    view["compute"] = "none" if info is None else info.state
    if info is not None and info.state == "asleep":
        view["compute_cause"] = info.state_cause
        view["compute_detail"] = info.state_detail
    return view


async def session_usage(session_id: str) -> dict[str, Any]:
    """The session's usage summed from its turn rows; a restricted key's from the rows whose ``key`` it is."""
    turns, input_tokens, output_tokens, cost = await get_run_index_store().session_usage(
        session_id, key=restricted_identity()
    )
    return {"turns": turns, "input_tokens": input_tokens, "output_tokens": output_tokens, "cost_usd": cost}


__all__ = ["caller", "not_yours", "reached_session", "session_usage", "session_view"]
