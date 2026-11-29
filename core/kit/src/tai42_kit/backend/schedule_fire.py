"""The schedule door: one function every scheduled fire — worker or run-once — drives through.

:func:`fire_schedule_door` is the ONE schedule-door mechanism. It takes RESOLVED inputs (a subject,
a door-layer state binding, a door contract, and whether a live receiver awaits the outcome),
deposits the ``schedule`` subject state context, fetches the run's parked interactions over it,
evaluates the door contract with ``$parked`` bound, and drives the shared
:func:`tai42_app.interactions.visit` — which applies the binding around the started tool alone, so a
``resume_expr`` resume never runs its continuation under the target's binding.

The worker enters it for every schedule's job (:func:`tai42_kit.backend.worker_fire.backend_fire`),
under the fire's identity bind.

Homed in kit's backend package so a backend plugin reaches it without importing the skeleton; it
drives the skeleton's ``visit`` only through the bound ``tai42_app`` handle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.interactions.door_contract import ParkableDoorMixin

from tai42_kit.interactions import DOOR_START_DEFAULT, evaluate_door_contract, parked_entries_for_jq
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_NAME, schedule_subject_context
from tai42_kit.utils.state_context import current_state_context

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from tai42_contract.interactions import VisitOutcome
    from tai42_contract.states import StateBinding, StateSubject

#: The role-gated feature the schedules' doors sit under.
SCHEDULE_FEATURE = "schedules"

#: The schedule door: every scheduled fire enters through it.
SCHEDULE_DOOR = DoorDeclaration(
    name=SCHEDULE_DOOR_NAME,
    identity="record",
    thread="one-shot",
    may_start=("tool-run", "model-call"),
    studio_page="scheduling",
    owner=__name__,
)


async def fire_schedule_door(
    dispatch_name: str,
    arguments: dict[str, Any],
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
    receives_outcome: bool,
) -> VisitOutcome:
    """Drive one schedule fire (a recurring worker fire, or the run-once create dispatch) through ``visit``.

    Deposits the ``schedule`` subject context, fetches the run's parked interactions over it, evaluates
    ``contract`` (an absent contract is the empty one — start the base ``arguments``, cancel/resume
    nothing) with ``$parked`` bound, and drives ``visit`` with ``state_binding`` applied around the
    start alone. ``receives_outcome`` is ``True`` for the run-once create (a live HTTP receiver takes
    the outcome inline) and ``False`` for a recurring worker fire (receiver-less — a park is
    subject-tracked and a ``to="caller"`` resume fires the run's own delivery).
    """
    with schedule_subject_context(subject):
        context = current_state_context()
        parked = await tai42_app.interactions.list_parked_for(context)
        outcome = await evaluate_door_contract(
            contract or ParkableDoorMixin(),
            arguments,
            parked_entries_for_jq(parked),
        )
        start = _schedule_start(dispatch_name, arguments, outcome)
        return await tai42_app.interactions.visit(
            target_name=dispatch_name,
            cancel=outcome.cancel,
            resume=outcome.resume,
            start=start,
            extras=outcome.extras,
            state_binding=state_binding,
            receives_outcome=receives_outcome,
        )


def _schedule_start(
    dispatch_name: str, arguments: dict[str, Any], outcome: Any
) -> Callable[[Mapping[str, Any]], Awaitable[Any]] | None:
    """The ``visit`` start callable for a schedule fire, or ``None`` when the contract starts nothing.

    ``None`` means a declared ``start_expr`` yielded null — nothing is started (the run's parked
    interactions may still be cancelled or resumed). With no ``start_expr`` the fire dispatches its
    stored ``arguments`` unchanged; a ``start_expr`` object replaces them. The ``extras`` ``visit``
    hands the callable reach the started run's dispatch.
    """
    if outcome.start is None:
        return None
    kwargs = arguments if outcome.start is DOOR_START_DEFAULT else outcome.start

    async def _start(extras: Mapping[str, Any]) -> Any:
        return await tai42_app.tools.run_tool(dispatch_name, kwargs, offload_sync=True, extras=extras)

    return _start


__all__ = ["SCHEDULE_DOOR", "fire_schedule_door"]
