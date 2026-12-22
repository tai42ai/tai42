"""A tool reporting the state context it runs under, loaded through a manifest ``tools:`` entry."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_skeleton.states.context import current_state_context


@tai42_app.tools.tool
def read_door_context() -> dict[str, object]:
    """The door, thread, subject presence and actor of the state context the call runs under."""
    context = current_state_context()
    if context is None:
        return {"door": None}
    return {
        "door": context.door,
        "thread": context.thread,
        "has_subject": context.candidates is not None,
        "actor": context.actor,
    }
