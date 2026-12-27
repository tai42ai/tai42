"""The rule that a state holding a ``programs`` template takes no custom jq from a door binding.

A state holding a ``reads: "programs"`` template is read and changed only through its templates'
programs. A door binding is refused a custom injection or update jq on such a state when it is
saved (the binding save rule, which words its refusal here). Every write that makes a state hold
such a template runs the attach validators: an attach, an attachment declarations rewrite, a
template replace and a binding's own declared templates. The attach validator here refuses each
of them while a stored door binding (a preset, a conversation config, a hook or a schedule) holds
a custom slot on that state, or a binding admitted earlier into the open save region (a restore
admits many before it writes them) does. The holder whose binding is being saved is not judged by
its stored version — the save region replaces it, and detaches these attachments if that save
does not complete — its new binding is judged by the save rule. A ``free`` template reads no
store.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from tai42_contract.states import StateBinding
from tai42_contract.states.errors import TemplateValidationError

from tai42_skeleton.tools import holder_kinds

if TYPE_CHECKING:
    from tai42_contract.states import StateAttach
    from tai42_contract.states.models import StateTemplateDocument


class BindingHolder(NamedTuple):
    """A stored door binding's holder: its family (a holder kind) and its name within the family."""

    kind: str
    name: str

    def label(self) -> str:
        """The holder as a refusal names it, e.g. ``preset 'echo-run'``."""
        return f"{self.kind} {self.name!r}"


def preset_holder(name: str) -> BindingHolder:
    """The preset ``name``."""
    return BindingHolder(holder_kinds.PRESET.kind, name)


def conversation_config_holder(target_kind: str, target_name: str) -> BindingHolder:
    """The conversation config of the ``target_kind`` target ``target_name``."""
    return BindingHolder(holder_kinds.CONVERSATION_CONFIG.kind, f"{target_kind}/{target_name}")


def hook_holder(name: str) -> BindingHolder:
    """The hook ``name``."""
    return BindingHolder(holder_kinds.HOOK.kind, name)


def schedule_holder(name: str) -> BindingHolder:
    """The stored schedule ``name``."""
    return BindingHolder(holder_kinds.SCHEDULE.kind, name)


_saving_holder: ContextVar[BindingHolder | None] = ContextVar("tai42_saving_binding_holder", default=None)


_region_bindings: ContextVar[list[tuple[BindingHolder, StateBinding]] | None] = ContextVar(
    "tai42_region_door_bindings", default=None
)


@contextmanager
def region_bindings_scope() -> Iterator[list[tuple[BindingHolder, StateBinding]]]:
    """Open the list of bindings a save region admitted and has not yet written.

    Each replaces its holder's stored binding for the attach validator.
    """
    pending: list[tuple[BindingHolder, StateBinding]] = []
    token = _region_bindings.set(pending)
    try:
        yield pending
    finally:
        _region_bindings.reset(token)


@contextmanager
def saving_holder_scope(holder: BindingHolder | None) -> Iterator[None]:
    """Name the holder whose binding the enclosed admissions and attaches are saving.

    ``None`` replaces no stored binding.
    """
    token = _saving_holder.set(holder)
    try:
        yield
    finally:
        _saving_holder.reset(token)


def custom_slots(attach: StateAttach) -> list[Literal["injection", "update"]]:
    """The custom-jq slot kinds ``attach`` holds, injections first: a ``programs`` state refuses each."""
    slots: list[Literal["injection", "update"]] = []
    if any(injection.jq is not None for injection in attach.input_injections):
        slots.append("injection")
    if any(update.jq is not None for update in attach.updates):
        slots.append("update")
    return slots


def programs_custom_slot_refusal(
    binding: str, slot: Literal["injection", "update"], state: str, programs: Sequence[str]
) -> str:
    """The refusal of ``binding``'s custom ``slot`` jq on ``state``, which holds the ``programs`` templates."""
    return (
        f"{binding} {slot} jq on state {state!r} is refused: the state holds the programs template(s) "
        f"{list(programs)}, read and changed only through its template's programs; use a template_jq {slot}"
    )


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
    from tai42_skeleton.conversations.cache import get_conversations_manager

    manager = get_conversations_manager()
    if not manager.durable:
        return []
    configs, unreadable = await manager.target_configs.list()
    if unreadable:
        raise RuntimeError(f"{unreadable} stored conversation config(s) could not be read")
    return [
        (conversation_config_holder(target_kind, target_name), config.state_binding)
        for (target_kind, target_name), config in sorted(configs.items())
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

    from tai42_skeleton.operations import NotSupportedError
    from tai42_skeleton.operations.schedules import export_schedules_raw

    try:
        records = await export_schedules_raw()
    except NotSupportedError:
        return []
    return [
        (schedule_holder(record.name), StateBinding.model_validate(raw))
        for record in records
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
    return kind.owned_kind is None or bool(await record_reach.names_in_reach(kind.owned_kind, kind.tag, {holder.name}))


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
