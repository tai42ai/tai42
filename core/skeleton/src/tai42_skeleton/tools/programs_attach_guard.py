"""The rule that a state holding a ``programs`` template takes no custom jq from a door binding.

A state holding a ``reads: "programs"`` template is read and changed only through its templates'
programs. A door binding's custom injection or update jq on such a state is refused, whichever of
the two is written second: the binding, or the template on the state. Here are the slots the rule
judges and its words, the holder a stored door binding belongs to, and what an open save region
has the rule judge in place of a stored binding: the holder being saved and the bindings admitted.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Literal, NamedTuple

from tai42_contract.states import StateBinding

from tai42_skeleton.tools import holder_kinds

if TYPE_CHECKING:
    from tai42_contract.states import StateAttach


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
