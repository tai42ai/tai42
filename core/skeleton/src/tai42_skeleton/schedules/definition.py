"""The schedule definition check, the create door's and the schedules restore's: the door contract and the binding."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.interactions import ParkableDoorMixin
from tai42_contract.states import StateBinding

from tai42_skeleton.storage.references import assert_templates_recorded, assert_templates_usable
from tai42_skeleton.template.stored_refs import door_contract_template_refs

if TYPE_CHECKING:
    from tai42_skeleton.tools.state_binding import BindingCheck


async def check_schedule_definition(state_binding: StateBinding | None, contract: ParkableDoorMixin | None) -> None:
    """The create door's check: each stored id the contract and the binding name is the writer's use of it.

    A refusal raises the check's own error (a ``ValueError`` with one line per id, or a states
    refusal), which the caller classifies by type; any other error is a store or transport failure.
    """
    from tai42_skeleton.tools import state_binding as binding_validation

    if contract is not None:
        await assert_templates_usable(door_contract_template_refs(contract), ValueError)
    await _check_binding(state_binding, binding_validation.validate_and_attach_binding)


async def check_restored_schedule_definition(
    state_binding: StateBinding | None, contract: ParkableDoorMixin | None
) -> None:
    """The schedules restore's check: each stored id the contract names is a recorded stored file, its binding's too.

    A restore is no principal's use of those files. Refusals as :func:`check_schedule_definition`.
    """
    from tai42_skeleton.tools import state_binding as binding_validation

    if contract is not None:
        await assert_templates_recorded(door_contract_template_refs(contract), ValueError)
    await _check_binding(state_binding, binding_validation.validate_restored_binding)


async def _check_binding(state_binding: StateBinding | None, check_binding: BindingCheck) -> None:
    """Pass the binding through the entry's ``check_binding``, attaching its templates; a schedule with none passes."""
    if state_binding is None:
        return
    from tai42_skeleton.app import instance

    await check_binding(instance.app, state_binding)
