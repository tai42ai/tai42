"""Who holds a state, a state template and a jq library file: the platform's own listers and referees.

A state is held by every record whose state binding names it, and by every preset, hook and schedule
over a state tool with the state's name fixed in its arguments. One lister per holder kind answers
for the presets' active bodies, the conversation target configs, the hooks and the schedules; a
plugin registers a lister for each kind it binds with. All the listers together are the one referee
of the state kind, so a state's own reads, its delete and an account's end read the same holders.
A record that names no state, a hook that targets the state's subject kind among them, holds none.

A state template is held by every state it is attached on, and by the callers of the defs of its jq file, as a jq
library file is by those of its own (:mod:`~tai42_skeleton.jq_library.callers`).

Every answer is keyed by the held name and only reads. The registries are reset on every
``start()``, so the platform's entries register again at each boot and reload.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from tai42_contract.states.binding import StateBinding
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, STATE_KIND, STATE_TEMPLATE_KIND
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.jq_library.callers import library_file_callers, template_file_callers
from tai42_skeleton.operations.reference_graph import settled_target, stored_target_configs
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.holder_kinds import HolderKind

_Held = dict[str, list[ReferenceHolder]]

#: The builtin tools that take the name of the state they act on as their ``state`` argument.
_STATE_TOOLS: Final = frozenset({"state_read", "state_replace", "state_merge", "state_apply", "state_apply_program"})


def _named_states(binding: StateBinding | None, asked: frozenset[str]) -> list[str]:
    """Each state of ``asked`` that ``binding`` names, once, in the binding's order."""
    if binding is None:
        return []
    return [state for state in dict.fromkeys(attach.state for attach in binding.states) if state in asked]


def _fixed_state(target: str, arguments: Mapping[str, Any], asked: frozenset[str]) -> tuple[str, str] | None:
    """``(state tool, state)`` where a call of ``target`` with ``arguments`` runs a state tool on one of ``asked``."""
    state = arguments.get("state")
    if not isinstance(state, str) or state not in asked:
        return None
    tool = settled_target(target)
    return (tool, state) if tool in _STATE_TOOLS else None


def _hold(
    held: _Held,
    kind: HolderKind,
    name: str,
    binding: StateBinding | None,
    call: tuple[str, Mapping[str, Any]] | None,
    asked: frozenset[str],
) -> None:
    """Add to ``held`` the record ``name`` under each state its ``binding`` or its tool ``call`` names."""
    for state in _named_states(binding, asked):
        summary = f"{kind.kind} {name!r} binds state {state!r}"
        held.setdefault(state, []).append(kind.holder(name=name, summary=summary))
    if call is not None and (fixed := _fixed_state(*call, asked)) is not None:
        tool, state = fixed
        summary = f"{kind.kind} {name!r} runs {tool!r} with state {state!r}"
        held.setdefault(state, []).append(kind.holder(name=name, summary=summary))


async def preset_holders(states: frozenset[str]) -> _Held:
    """The stored presets whose active body holds one of ``states``."""
    held: _Held = {}
    for name, body in sorted((await instance.app.presets.list_active_bodies()).items()):
        _hold(held, holder_kinds.PRESET, name, body.state_binding, (body.base_tool, body.fixed_kwargs), states)
    return held


async def conversation_config_holders(states: frozenset[str]) -> _Held:
    """The conversation target configs whose binding names one of ``states``."""
    held: _Held = {}
    for (target_kind, target_name), config in sorted((await stored_target_configs()).items()):
        for state in _named_states(config.state_binding, states):
            held.setdefault(state, []).append(
                holder_kinds.CONVERSATION_CONFIG.holder(
                    name=target_name,
                    locator={"target_kind": target_kind},
                    summary=f"conversation config {target_kind}/{target_name} binds state {state!r}",
                )
            )
    return held


async def hook_holders(states: frozenset[str]) -> _Held:
    """The hooks that hold one of ``states``."""
    from tai42_skeleton.hooks.cache import get_hooks_manager

    held: _Held = {}
    for name, params in sorted((await get_hooks_manager().list_hooks()).items()):
        call = (params.target_name, params.tool_kwargs) if params.target_kind == "tool" else None
        _hold(held, holder_kinds.HOOK, name, params.state_binding, call, states)
    return held


async def schedule_holders(states: frozenset[str]) -> _Held:
    """The stored schedules, a paused one too, that hold one of ``states``."""
    from tai42_kit.utils.schedule_subject import pop_schedule_state_binding

    from tai42_skeleton.operations.schedules import stored_schedules

    held: _Held = {}
    for record in await stored_schedules():
        arguments = dict(record.kwargs)
        binding = pop_schedule_state_binding(arguments)
        call = (record.target_name, arguments) if record.target_kind == "tool" else None
        _hold(held, holder_kinds.SCHEDULE, record.name, binding, call, states)
    return held


async def template_attachment_holders(templates: frozenset[str]) -> _Held:
    """The states each of ``templates`` is attached on; none while the states feature is off."""
    from tai42_skeleton.states.db import states_store_configured
    from tai42_skeleton.states.store.store import PostgresStatesStore

    if not states_store_configured():
        return {}
    held: _Held = {}
    for template, state in await PostgresStatesStore().list_states_attaching(sorted(templates)):
        summary = f"state declaration {state!r} attaches {template!r}"
        held.setdefault(template, []).append(holder_kinds.STATE_DECLARATION.holder(name=state, summary=summary))
    return held


def register_platform_consumer_listers() -> None:
    """Register the platform's listers of a state's holders, and the referees of the three kinds.

    A startup and reload handler: the registries are reset on every ``start()``.
    """
    app = instance.app
    for kind, lister in (
        (holder_kinds.PRESET, preset_holders),
        (holder_kinds.CONVERSATION_CONFIG, conversation_config_holders),
        (holder_kinds.HOOK, hook_holders),
        (holder_kinds.SCHEDULE, schedule_holders),
    ):
        app.states.register_consumer_lister(kind.kind, lister)
    app.tools.register_delete_referee(app._states_service.holders_of, STATE_KIND.key)
    app.tools.register_delete_referee(template_attachment_holders, STATE_TEMPLATE_KIND.key)
    app.tools.register_delete_referee(template_file_callers, STATE_TEMPLATE_KIND.key)
    app.tools.register_delete_referee(library_file_callers, JQ_LIBRARY_FILE_KIND.key)
