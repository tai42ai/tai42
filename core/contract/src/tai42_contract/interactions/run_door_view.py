"""The door of the run in force, seen from inside it: read as one value off the run's frames and the app."""

from __future__ import annotations

from tai42_contract.interactions.binding_in_force import binding_in_force
from tai42_contract.interactions.caller_ask_landing import door_caller_ask_landing
from tai42_contract.interactions.follow_up import current_follow_up
from tai42_contract.interactions.run_door import RunDoor, SeenRunDoor
from tai42_contract.states.context import current_state_context

__all__ = ["current_run_door", "see_run_door"]


def see_run_door() -> SeenRunDoor | None:
    """The door of the run in force, nothing of it taken; ``None`` outside any run.

    The binding's run input is copied, so a later change of the live arguments never reaches what is stored.
    """
    # Function-local: the app and the tools package load this package as they load.
    from tai42_contract.app import tai42_app
    from tai42_contract.tools.call_frame import get_run_delivery, get_run_delivery_id

    run_delivery_id = get_run_delivery_id()
    if run_delivery_id is None:
        return None
    in_force = binding_in_force()
    deferred = None if in_force is None else in_force.deferred
    identity, fingerprint = tai42_app.interactions.current_fire_identity() or (None, None)
    door = RunDoor(
        run_delivery_id=run_delivery_id,
        delivery=get_run_delivery(),
        identity=identity,
        fingerprint=fingerprint,
        deferred_binding=(
            None if deferred is None else deferred.model_copy(update={"run_input": dict(deferred.run_input)})
        ),
        state_context=current_state_context(),
        caller_ask_landing=door_caller_ask_landing(),
        record_frames=tai42_app.interactions.run_record_frames(),
        follow_up=current_follow_up(),
    )
    return SeenRunDoor(door, in_force)


def current_run_door() -> RunDoor | None:
    """The door of the run in force, its deferred binding taken; ``None`` outside any run."""
    seen = see_run_door()
    return None if seen is None else seen.take()
