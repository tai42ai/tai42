"""The platform's attach validator: no ``programs`` template on a state a stored door binding holds custom jq on.

Whatever makes a state hold a template is judged by the attach validators. The one here refuses a
``reads: "programs"`` template while a stored door binding (a preset, a conversation config, a hook
or a schedule) holds a custom slot on that state, or a binding admitted earlier into the open save
region does. The holder whose binding is being saved is not judged by its stored version — the save
region replaces it, and detaches these attachments if that save does not complete — its new binding
is judged by the save rule. A ``free`` template reads no store.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.states import StateBinding
from tai42_contract.states.errors import TemplateValidationError

from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.programs_attach_guard import (
    BindingHolder,
    _region_bindings,
    _saving_holder,
    conversation_config_holder,
    custom_slots,
    hook_holder,
    preset_holder,
    programs_custom_slot_refusal,
    schedule_holder,
)

if TYPE_CHECKING:
    from tai42_contract.states.models import StateTemplateDocument


async def _preset_bindings() -> list[tuple[BindingHolder, StateBinding]]:
    """Each stored preset's active door binding; a deployment with no preset store holds none."""
    from tai42_skeleton.app import instance

    return [
        (preset_holder(name), body.state_binding)
        for name, body in sorted((await instance.app.presets.list_active_bodies()).items())
        if body.state_binding is not None
    ]


async def _conversation_config_bindings() -> list[tuple[BindingHolder, StateBinding]]:
    """Each stored conversation target config's door binding; a non-durable backend holds none."""
    from tai42_skeleton.operations.reference_graph import stored_target_configs

    return [
        (conversation_config_holder(target_kind, target_name), config.state_binding)
        for (target_kind, target_name), config in sorted((await stored_target_configs()).items())
        if config.state_binding is not None
    ]


async def _hook_bindings() -> list[tuple[BindingHolder, StateBinding]]:
    """Each registered hook's door binding."""
    from tai42_skeleton.hooks.cache import get_hooks_manager

    return [
        (hook_holder(params.name), params.state_binding)
        for _key, params in sorted((await get_hooks_manager().list_hooks()).items())
        if params.state_binding is not None
    ]


async def _schedule_bindings() -> list[tuple[BindingHolder, StateBinding]]:
    """Each stored schedule's door binding, read under the kit's reserved key; no scheduling backend holds none."""
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    from tai42_skeleton.operations.schedules import stored_schedules

    return [
        (schedule_holder(record.name), StateBinding.model_validate(raw))
        for record in await stored_schedules()
        if (raw := record.kwargs.get(SCHEDULE_STATE_BINDING_ARG)) is not None
    ]


async def _stored_door_bindings() -> list[tuple[BindingHolder, StateBinding]]:
    """Every stored door binding with the holder it belongs to; a store that cannot be read raises."""
    return [
        *await _preset_bindings(),
        *await _conversation_config_bindings(),
        *await _hook_bindings(),
        *await _schedule_bindings(),
    ]


_KIND_OF_FAMILY = {
    kind.kind: kind
    for kind in (holder_kinds.PRESET, holder_kinds.CONVERSATION_CONFIG, holder_kinds.HOOK, holder_kinds.SCHEDULE)
}


async def _caller_may_read(holder: BindingHolder) -> bool:
    """Whether the acting caller may read the stored ``holder``: its kind's feature, and the record where one is owned.

    A holder of the open save region is the caller's own to save, and may be stored under no name yet.
    """
    from tai42_skeleton.access_control import feature_reach
    from tai42_skeleton.operations import record_reach

    if any(holder == admitted for admitted, _binding in _region_bindings.get() or []):
        return True
    kind = _KIND_OF_FAMILY[holder.kind]
    if not await feature_reach.readable_feature_tags({kind.tag}):
        return False
    return kind.owned_kind is None or bool(await record_reach.names_in_reach(kind.owned_kind, {holder.name}))


async def refuse_custom_slots_on_programs_attach(
    state: str,
    path: list[str],
    template_doc: StateTemplateDocument,
    declarations: dict[str, Any],
    effective: dict[str, Any],
) -> None:
    """Refuse making ``state`` hold the ``programs`` ``template_doc`` while a stored binding has a custom slot there.

    The rule is per state, wherever on it the template sits. A binding the open save region admitted
    replaces its holder's stored one; the binding of the holder being saved is skipped: the save
    replaces it. The refusal names the holder only to a caller who may read it.
    """
    del path, declarations, effective
    if template_doc.reads != "programs":
        return
    saving = _saving_holder.get()
    judged = dict(await _stored_door_bindings())
    judged.update(_region_bindings.get() or [])
    for holder, binding in judged.items():
        if holder == saving:
            continue
        for attach in binding.states:
            if attach.state != state:
                continue
            slots = custom_slots(attach)
            if slots:
                held_by = (
                    f"{holder.label()} state binding"
                    if await _caller_may_read(holder)
                    else "a stored state binding you may not read: its"
                )
                raise TemplateValidationError(
                    programs_custom_slot_refusal(held_by, slots[0], state, [template_doc.name])
                )


def register_platform_attach_validators() -> None:
    """Register the platform's own attach validator on the live states facet.

    Called each ``start()``/reload: the attach-validator registry is reset each epoch, so the
    platform's validator re-arms beside the plugins' re-registrations.
    """
    from tai42_skeleton.app import instance

    instance.app.states.register_attach_validator(refuse_custom_slots_on_programs_attach)
