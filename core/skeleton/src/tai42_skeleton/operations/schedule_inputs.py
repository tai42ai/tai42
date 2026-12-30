"""The create of a schedule whose target is a session or an agent: each fire one input of a session, no tool run.

A recurring one is written through the backend's write of such a schedule with its stored input, its subject, its
binding, its firing identity and its start program as the reserved stamps its fire pops; its stored input's media are
bound to it and the media its previous definition held that it no longer names released. A run-once one stores
nothing: its one fire is the caller's own act at the create's door, handed over at once to the caller's session its
target names or to one opened from the template as the caller's own, with no entry of the session map, and it answers
``{session_id, input_id, turn}``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any, Literal

from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.backend import SCHEDULE_GET_TOOL, SCHEDULE_INPUT_WRITE_TOOL, SCHEDULE_KIND, ScheduleCadence
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateBinding, StateSubject
from tai42_kit.backend import fire_schedule_input
from tai42_kit.interactions.start_program import StartProgramError
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_INPUT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STATE_BINDING_ARG,
    SCHEDULE_SUBJECT_ARG,
    platform_schedule_write,
)

from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations._authority import resolve_caller
from tai42_skeleton.operations.definition_door import definition_door
from tai42_skeleton.operations.record_target import checked_record_target, record_input_written
from tai42_skeleton.operations.schedule_creation import (
    creator_fingerprint,
    derived_schedule_name,
    dispatch_schedule_creation,
)
from tai42_skeleton.ownership import creating_owner
from tai42_skeleton.schedules import check_schedule_definition
from tai42_skeleton.sessions.input_binding import InputBindingError
from tai42_skeleton.sessions.input_step_refusal import step_failure_text
from tai42_skeleton.tools.binding_save import binding_save


def stored_schedule_input(kwargs: Mapping[str, Any]) -> SessionInput | None:
    """The stored input a schedule's ``kwargs`` carry, ``None`` where they carry none."""
    held = kwargs.get(SCHEDULE_INPUT_ARG)
    return None if held is None else SessionInput.model_validate(held)


async def schedule_held_media(name: str) -> list[str]:
    """The media the stored input of the schedule ``name`` holds; none where no schedule of the name is stored."""
    stored = await tai42_app.tools.run_tool(SCHEDULE_GET_TOOL, {"name": name})
    kwargs = stored.get("kwargs") if isinstance(stored, dict) else None
    held = stored_schedule_input(kwargs) if isinstance(kwargs, dict) else None
    return [] if held is None else list(held.attachments)


async def _write_recurring(
    name: str,
    target_kind: Literal["session", "agent"],
    target_name: str,
    schedule_input: SessionInput,
    cadence: ScheduleCadence,
    stamps: dict[str, Any],
) -> None:
    """Write the schedule as the platform's own schedule write, then release what its previous definition held."""
    held = await schedule_held_media(name)
    arguments = {
        "name": name,
        "target_kind": target_kind,
        "target_name": target_name,
        "cadence": cadence.model_dump(mode="json"),
        "kwargs": {**stamps, SCHEDULE_INPUT_ARG: schedule_input.model_dump(mode="json")},
    }

    async def _submit() -> None:
        with platform_schedule_write():
            await tai42_app.tools.run_tool(SCHEDULE_INPUT_WRITE_TOOL, arguments)

    async with record_input_written(
        "schedule", name, target_kind, target_name, schedule_input, owner=creating_owner(SCHEDULE_KIND), held=held
    ):
        await dispatch_schedule_creation(SCHEDULE_INPUT_WRITE_TOOL, _submit)


def _recurring_stamps(
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    runs_as: str | None,
    fingerprint: str | None,
    contract: ParkableDoorMixin | None,
) -> dict[str, Any]:
    """The reserved door stamps a recurring fire at a session or an agent pops, from validated fields."""
    stamps: dict[str, Any] = {}
    if subject is not None:
        stamps[SCHEDULE_SUBJECT_ARG] = subject.model_dump(mode="json")
    if state_binding is not None:
        stamps[SCHEDULE_STATE_BINDING_ARG] = state_binding.model_dump(mode="json")
    if runs_as is not None:
        stamps[SCHEDULE_RUNS_AS_ARG] = runs_as
        stamps[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] = fingerprint
    if contract is not None:
        stamps[SCHEDULE_CONTRACT_ARG] = contract.model_dump(mode="json")
    return stamps


async def _fire_run_once(
    target_kind: Literal["session", "agent"],
    target_name: str,
    schedule_input: SessionInput,
    *,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
) -> dict[str, Any] | None:
    """Hand the run-once fire over as the caller's own act; a failing program or binding is a 400 on its member."""
    principal = acting_principal()
    if principal is None:
        raise BadRequestError("a run-once schedule at a session or an agent fires as its caller, and none is bound")
    await checked_record_target(target_kind, target_name, owner=principal)
    try:
        handed = await fire_schedule_input(
            target_kind,
            target_name,
            schedule_input,
            schedule=None,
            input_id=str(uuid.uuid4()),
            subject=subject,
            state_binding=state_binding,
            binding_owner=None,
            contract=contract,
        )
    except StartProgramError as exc:
        raise BadRequestError(step_failure_text(exc), extra={"field": "start_expr"}) from exc
    except InputBindingError as exc:
        raise BadRequestError(step_failure_text(exc), extra={"field": "state_binding"}) from exc
    except BadRequestError as exc:
        exc.extra.setdefault("field", "input")
        raise
    return None if handed is None else handed.model_dump(mode="json")


async def create_input_schedule(
    target_kind: Literal["session", "agent"],
    target_name: str,
    schedule_input: SessionInput,
    *,
    cadence: ScheduleCadence | None,
    schedule_name: str | None,
    runs_as: str | None,
    subject: StateSubject | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
) -> Any:
    """Create the schedule at a session or an agent: write a recurring one, or hand a run-once one's fire over now."""
    region = binding_save(instance.app) if state_binding is not None else nullcontext(None)
    if cadence is None:
        async with region as save:
            with definition_door("schedule"):
                await check_schedule_definition(save, state_binding, contract)
        return await _fire_run_once(
            target_kind, target_name, schedule_input, subject=subject, state_binding=state_binding, contract=contract
        )
    name = schedule_name or derived_schedule_name(
        target_name,
        {"target_kind": target_kind, "target_name": target_name, "input": schedule_input.model_dump(mode="json")},
        cadence,
        subject=subject,
        state_binding=state_binding,
        contract=contract,
    )
    async with region as save:
        with definition_door("schedule"):
            await check_schedule_definition(save, state_binding, contract, name=name)
        fingerprint = await creator_fingerprint(await resolve_caller(), runs_as)
        stamps = _recurring_stamps(
            subject=subject, state_binding=state_binding, runs_as=runs_as, fingerprint=fingerprint, contract=contract
        )
        await _write_recurring(name, target_kind, target_name, schedule_input, cadence, stamps)
    return None


__all__ = ["create_input_schedule", "schedule_held_media", "stored_schedule_input"]
