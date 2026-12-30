"""The door a run was started at: what is stored of it so the run goes on under it, and its own end goes back to it."""

from __future__ import annotations

from typing import NamedTuple

from pydantic import BaseModel, ConfigDict

from tai42_contract.interactions.binding_in_force import BindingInForce, binding_in_force
from tai42_contract.interactions.caller_ask_landing import CallerAskLanding, door_caller_ask_landing
from tai42_contract.interactions.continuation import DeliveryAddress
from tai42_contract.interactions.follow_up import RunFollowUp, current_follow_up
from tai42_contract.interactions.models.deferred_binding import DeferredBinding
from tai42_contract.ownership.record_frame import RecordFrame
from tai42_contract.states import StateContext
from tai42_contract.states.context import current_state_context

__all__ = ["RunDoor", "SeenRunDoor", "current_run_door", "see_run_door"]


class RunDoor(BaseModel):
    """The door of a run, as whoever stores the run keeps it.

    ``run_delivery_id`` is the run's delivery identity and ``delivery`` its out-of-band address, ``None`` for a door
    with no receiver. ``identity`` and ``fingerprint`` are the execution identity the run acts as, ``None`` for a run
    with none bound. ``deferred_binding`` is the door's state binding, applied once at the run's own end.
    ``state_context`` is whom the run's writes are about, ``caller_ask_landing`` the door's declaration of whether a
    caller ask lands. ``record_frames`` are the records the run itself is dispatched under, outermost first, and
    ``follow_up`` what follows its own end, ``None`` for a run nothing follows.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_delivery_id: str
    delivery: DeliveryAddress | None
    identity: str | None
    fingerprint: str | None
    deferred_binding: DeferredBinding | None
    state_context: StateContext | None
    caller_ask_landing: CallerAskLanding | None
    record_frames: tuple[RecordFrame, ...]
    follow_up: RunFollowUp | None


class SeenRunDoor(NamedTuple):
    """The door of a run as it stood when seen, and the binding in force then, which only storing the door takes."""

    door: RunDoor
    in_force: BindingInForce | None

    def take(self) -> RunDoor:
        """The door, for the run to be stored with: the binding's span notes that it was taken."""
        if self.in_force is not None:
            self.in_force.taken = True
        return self.door


def see_run_door() -> SeenRunDoor | None:
    """The door of the run in force, nothing of it taken; ``None`` outside any run.

    The binding's run input is copied, so a later change of the live arguments never reaches what is stored.
    """
    # Function-local: the tools package and the app import the app facets, which name this module's types.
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
