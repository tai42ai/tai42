"""The schedule definition check, the create door's and the schedules restore's: the door contract and the binding."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.interactions import ParkableDoorMixin
from tai42_contract.states import StateBinding

from tai42_skeleton.storage.references import assert_templates_recorded, assert_templates_usable
from tai42_skeleton.template.stored_refs import door_contract_template_refs

if TYPE_CHECKING:
    from tai42_skeleton.tools.binding_save import BindingSave
    from tai42_skeleton.tools.programs_attach_guard import BindingHolder


async def check_schedule_definition(
    save: BindingSave | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
    *,
    name: str | None = None,
) -> None:
    """The create door's check: the door contract, then the binding's admission into the open save region ``save``.

    ``save`` is ``None`` exactly when the definition carries no binding: only a binding opens a
    region. ``name`` is the stored schedule the definition saves, or ``None`` for one that is not
    stored (a run-once fire). Each stored id the contract and the binding name is the writer's use
    of it; the binding's templates are attached inside the region, which keeps them only if the
    schedule's write completes. A refusal raises the check's own error (a ``ValueError`` with one
    line per id, or a states refusal), which the caller classifies by type; any other error is a
    store or transport failure.
    """
    if contract is not None:
        await assert_templates_usable(door_contract_template_refs(contract), ValueError)
    if state_binding is None:
        return
    await _region(save).admit(state_binding, holder=_holder(name))


async def check_restored_schedule_definition(
    save: BindingSave | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
    *,
    name: str | None,
    owner: str | None,
) -> None:
    """The schedules restore's check: each stored id the contract names is a recorded stored file, its binding's too.

    A restore is no principal's use of those files, and it attaches no template. The binding's programs
    compile in the view of ``owner``, the archived schedule's. ``save``, ``name`` and refusals as
    :func:`check_schedule_definition`.
    """
    if contract is not None:
        await assert_templates_recorded(door_contract_template_refs(contract), ValueError)
    if state_binding is None:
        return
    await _region(save).admit_restored(state_binding, holder=_holder(name), owner=owner)


def _region(save: BindingSave | None) -> BindingSave:
    if save is None:
        raise AssertionError("a schedule binding is admitted into an open binding save region")
    return save


def _holder(name: str | None) -> BindingHolder | None:
    from tai42_skeleton.tools.programs_attach_guard import schedule_holder

    return None if name is None else schedule_holder(name)
