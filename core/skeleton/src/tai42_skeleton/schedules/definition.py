"""The schedule definition check the create door and the schedules restore share: the door contract and the binding."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.interactions import ParkableDoorMixin
from tai42_contract.states import StateBinding

from tai42_skeleton.template.references import assert_templates_stored
from tai42_skeleton.template.stored_refs import door_contract_template_refs

if TYPE_CHECKING:
    from tai42_skeleton.tools.binding_save import BindingSave


async def check_schedule_definition(
    save: BindingSave | None,
    state_binding: StateBinding | None,
    contract: ParkableDoorMixin | None,
    *,
    name: str | None = None,
) -> None:
    """Check a schedule's door contract, then admit its binding into the open save region ``save``.

    ``save`` is ``None`` exactly when the definition carries no binding: only a binding opens a
    region. ``name`` is the stored schedule the definition saves, or ``None`` for one that is not
    stored (a run-once fire). The stored template ids the contract's four expressions name must
    exist (a ``ValueError`` with one line per missing id); then the binding is validated and its
    templates attached inside the region, which keeps them only if the schedule's write completes.
    A refusal raises the check's own error (a ``ValueError`` or a states refusal), which each
    caller classifies by type; any other error is a store or transport failure.
    """
    from tai42_skeleton.app import instance

    if contract is not None:
        await assert_templates_stored(instance.app.storage.provider, door_contract_template_refs(contract), ValueError)
    if state_binding is None:
        return
    if save is None:
        raise AssertionError("a schedule binding is admitted into an open binding save region")
    from tai42_skeleton.tools.programs_attach_guard import schedule_holder

    await save.admit(state_binding, holder=None if name is None else schedule_holder(name))
