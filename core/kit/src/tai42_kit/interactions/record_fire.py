"""A stored record's fire at a ``session`` or an ``agent`` target, built by its start program for the hand-over.

Every record whose whole payload is known at its fire (a schedule, a hook) builds its fire at a session or an agent
target through :func:`record_input_fire`, under the fire's state context: the start program runs over the fire's
document with the run's parked interactions bound as ``$parked`` (read only where a program is set); what it builds is
the whole input and null builds none, so nothing is handed over; without a program the record's default input is the
input. The fire, carrying the record's state binding, is handed over through the bound ``tai42_app``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from tai42_contract.app import tai42_app
from tai42_contract.sessions import RecordInputFire

from tai42_kit.interactions.door_contract import parked_entries_for_jq
from tai42_kit.interactions.start_program import evaluate_start_program

if TYPE_CHECKING:
    from tai42_contract.interactions.door_contract import ParkableDoorMixin
    from tai42_contract.sessions import SessionInput, SessionOrigin
    from tai42_contract.states import StateBinding, StateContext


async def record_input_fire(
    target_kind: Literal["session", "agent"],
    target_name: str,
    *,
    origin: SessionOrigin | None,
    input_id: str,
    default_input: SessionInput,
    document: Any,
    contract: ParkableDoorMixin | None,
    state_binding: StateBinding | None,
    binding_owner: str | None,
    context: StateContext | None,
) -> RecordInputFire | None:
    """The fire to hand over as the input ``input_id``; ``None`` where its start program built none.

    ``document`` is what the start program reads; ``context`` the fire's state context, the binding's;
    ``binding_owner`` the owner of the record that holds the binding, ``None`` where the caller gave it. A failed
    program raises :class:`~tai42_kit.interactions.start_program.StartProgramError`; any other failure of its run
    propagates as itself.
    """
    built: Any = None
    if contract is not None and contract.start_expr is not None:
        parked = await tai42_app.interactions.list_parked_for(context)
        outcome = await evaluate_start_program(contract, document, parked_entries_for_jq(parked))
        if outcome.start is None:
            return None
        built = outcome.start
    return RecordInputFire(
        target_kind=target_kind,
        target_name=target_name,
        origin=origin,
        input_id=input_id,
        default_input=default_input,
        built=built,
        state_binding=state_binding,
        binding_owner=binding_owner,
        state_context=context,
    )


__all__ = ["record_input_fire"]
