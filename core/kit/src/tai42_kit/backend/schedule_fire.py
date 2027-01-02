"""The schedule door: the functions every scheduled fire — worker or run-once — drives through, one per target kind.

:func:`fire_schedule_door` is the schedule-door mechanism of a ``tool`` target. It takes RESOLVED inputs (a subject,
a door-layer state binding, a door contract, and whether a live receiver awaits the outcome),
deposits the ``schedule`` subject state context, fetches the run's parked interactions over it,
evaluates the door contract with ``$parked`` bound, and hands the fire to its tool through the bound
``tai42_app`` hand-over, which drives the shared visit — applying the binding around the started tool alone, so a
``resume_expr`` resume never runs its continuation under the target's binding.

:func:`fire_schedule_input` is the mechanism of a ``session`` or ``agent`` target: under the same subject context it
runs the schedule's start program over its stored input, then hands the fire over, with the binding, as one input of
a session through the bound ``tai42_app`` hand-over.

The worker enters one of them for every schedule's job (:func:`tai42_kit.backend.worker_fire.backend_fire`),
under the fire's identity bind.

Homed in kit's backend package so a backend plugin reaches it without importing the skeleton; it
drives the skeleton's hand-over only through the bound ``tai42_app`` handle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import ToolHandOver
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.sessions import SessionOrigin, SessionOriginRecord

from tai42_kit.interactions import DOOR_START_DEFAULT, door_contract_view, evaluate_door_contract, parked_entries_for_jq
from tai42_kit.interactions.door_contract import DOOR_EXPRESSION_FAILURES
from tai42_kit.interactions.record_fire import record_input_fire
from tai42_kit.interactions.start_program import raised_as_start_program_error
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_NAME, schedule_subject_context
from tai42_kit.utils.state_context import current_state_context

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from tai42_contract.interactions import VisitOutcome
    from tai42_contract.retry import RetryLevel
    from tai42_contract.sessions import HandedInput, SessionInput
    from tai42_contract.states import StateBinding, StateSubject


#: The schedule door: every scheduled fire enters through it.
SCHEDULE_DOOR = DoorDeclaration(
    name=SCHEDULE_DOOR_NAME,
    identity="record",
    thread="session",
    may_start=("tool-run", "model-call"),
    studio_page="scheduling",
    owner=__name__,
)


class ScheduleExpressionError(ValueError):
    """An expression of the schedule's own contract failed, before anything of the fire was handed to its tool."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT


async def fire_schedule_door(
    dispatch_name: str,
    arguments: dict[str, Any],
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    binding_owner: str | None,
    contract: ParkableDoorMixin | None,
    retry: RetryLevel,
    receives_outcome: bool,
) -> VisitOutcome:
    """Hand one schedule fire (a recurring worker fire, or the run-once create dispatch) to its tool.

    Deposits the ``schedule`` subject context, fetches the run's parked interactions over it, evaluates
    ``contract`` (an absent contract is the empty one — start the base ``arguments``, cancel/resume
    nothing) with ``$parked`` bound, and hands the visit's request over, with ``state_binding`` applied
    around the start alone; ``binding_owner`` is the owner of the schedule that holds the
    binding and the contract, ``None`` where the caller gave them. The contract's programs compose in
    that principal's view of the jq library. ``retry`` is the schedule's choice, which the started tool's
    call is made at. ``receives_outcome`` is ``True`` for the run-once create (a live
    HTTP receiver takes the outcome inline) and ``False`` for a recurring worker fire (receiver-less — a park is
    subject-tracked and a ``to="caller"`` resume fires the run's own delivery).

    An expression of ``contract`` that fails raises :class:`ScheduleExpressionError` with its own words; whatever
    the hand-over raises, the tool's own failing expression included, propagates as itself.
    """
    with schedule_subject_context(subject):
        context = current_state_context()
        parked = await tai42_app.interactions.list_parked_for(context)
        try:
            async with door_contract_view(contract, _programs_owner(binding_owner)):
                outcome = await evaluate_door_contract(
                    contract or ParkableDoorMixin(),
                    arguments,
                    parked_entries_for_jq(parked),
                )
        except DOOR_EXPRESSION_FAILURES as exc:
            raise ScheduleExpressionError(str(exc)) from exc
        start = _schedule_start(dispatch_name, arguments, outcome, retry=retry, receives_outcome=receives_outcome)
        return await tai42_app.interactions.hand_over_to_tool(
            ToolHandOver(
                target_name=dispatch_name,
                cancel=outcome.cancel,
                resume=outcome.resume,
                start=start,
                extras=outcome.extras,
                state_binding=state_binding,
                binding_owner=binding_owner,
                receives_outcome=receives_outcome,
            )
        )


async def fire_schedule_input(
    target_kind: Literal["session", "agent"],
    target_name: str,
    schedule_input: SessionInput,
    *,
    schedule: str | None,
    input_id: str,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    binding_owner: str | None,
    contract: ParkableDoorMixin | None,
) -> HandedInput | None:
    """Hand one schedule fire at a session or an agent target over as one input; ``None`` where none is built.

    The fire is built under the ``schedule`` subject context, its start program reading the stored input
    (:func:`~tai42_kit.interactions.record_fire.record_input_fire`). ``schedule`` names a recurring schedule, whose
    fire is the schedule door's and whose agent target's session the map keys by the schedule's name; ``None`` is a
    run-once create's fire, the caller's own act under the door it entered by, which takes no entry of the map.
    ``input_id`` is the fire's identity, the input's id: a recurring fire's is the id of the job that runs it, so the
    job run again delivers the input it delivered. ``binding_owner`` is the owner of the schedule
    that holds the binding and the contract, ``None`` where the caller gave them: the start program
    composes in that principal's view of the jq library. A failed program, a failed injection of
    the binding and every refusal of the input's write raise.
    """
    with schedule_subject_context(subject):
        with raised_as_start_program_error():
            async with door_contract_view(contract, _programs_owner(binding_owner)):
                fire = await record_input_fire(
                    target_kind,
                    target_name,
                    origin=None
                    if schedule is None
                    else SessionOrigin(record=SessionOriginRecord(kind="schedule", name=schedule), key=schedule),
                    input_id=input_id,
                    default_input=schedule_input,
                    document=schedule_input.model_dump(mode="json"),
                    contract=contract,
                    state_binding=state_binding,
                    binding_owner=binding_owner,
                    context=current_state_context(),
                )
        if fire is not None and schedule is not None:
            return await tai42_app.interactions.hand_over_record_input(fire)
    # A run-once fire is its caller's act: its input is written under the door the create entered by.
    return None if fire is None else await tai42_app.interactions.hand_over_record_input(fire)


def _programs_owner(binding_owner: str | None) -> str | None:
    """Whose the fire's programs are: ``binding_owner``'s, or, of a fire no schedule holds, its caller's."""
    return acting_principal() if binding_owner is None else binding_owner


def _schedule_start(
    dispatch_name: str, arguments: dict[str, Any], outcome: Any, *, retry: RetryLevel, receives_outcome: bool
) -> Callable[[Mapping[str, Any]], Awaitable[Any]] | None:
    """The ``visit`` start callable for a schedule fire, or ``None`` when the contract starts nothing.

    ``None`` means a declared ``start_expr`` yielded null — nothing is started (the run's parked
    interactions may still be cancelled or resumed). With no ``start_expr`` the fire dispatches its
    stored ``arguments`` unchanged; a ``start_expr`` object replaces them. The ``extras`` ``visit``
    hands the callable reach the started run's dispatch. A failed call's result is the outcome a live
    receiver reads; with none (``receives_outcome`` false) it is raised, and the fire fails.
    """
    if outcome.start is None:
        return None
    kwargs = arguments if outcome.start is DOOR_START_DEFAULT else outcome.start

    async def _start(extras: Mapping[str, Any]) -> Any:
        return await tai42_app.tools.run_tool(
            dispatch_name,
            kwargs,
            offload_sync=True,
            extras=extras,
            raise_failed_result=not receives_outcome,
            retry=retry,
        )

    return _start


__all__ = ["SCHEDULE_DOOR", "ScheduleExpressionError", "fire_schedule_door", "fire_schedule_input"]
