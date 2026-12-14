"""The line naming a pending save that holds writes under a conversation target.

An erase's drain names the saves it cannot finish, and the tool-rename referee the saves that hold
a tool's target, in these words.
"""

from __future__ import annotations


def save_under_target_line(save_id: int, status: str, where: str) -> str:
    """The line naming the pending save ``save_id`` in ``status`` under ``where``; an unknown status raises."""
    if status == "failed":
        return f"failed pending state save {save_id} holds writes under {where}; an operator must retry or discard it"
    if status in ("calls", "running"):
        return f"pending state save {save_id} under {where} is still running its deferred calls"
    if status == "pending":
        return f"pending state save {save_id} under {where} is not applied yet"
    if status == "awaiting_outcome":
        return f"pending state save {save_id} under {where} is still awaiting its reply's outcome"
    if status == "parked":
        return (
            f"pending state save {save_id} under {where} holds writes of a parked turn until the turn sends its "
            "reply; an operator may discard it"
        )
    raise ValueError(f"pending state save {save_id} under {where} has an unknown status {status!r}")
