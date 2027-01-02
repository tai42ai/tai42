"""The platform's template-delete referees: one per stored shape that can name a stored template id.

Each reads its stored rows through the reader its write door checks, so what a write refuses
to store and what a delete refuses to remove are the same list, and answers every stored
template id those rows name; a preset's map alone does not hold an id its inline text names only
under ``ignore missing``. Only active rows are read: a rollback is a write door and checks
the ids of the version it re-activates. A referee whose feature is off answers ``{}`` without
reading a store; a row it cannot read raises.

Each holder, under the id it names: locator ``{"template": <id>, "site": <site>}`` plus the
kind's own fields, summary ``<kind> '<name>' names '<id>' at <site>``; one holder per (row, id,
site), in the row's read order. Each holder carries its kind's feature tag (:mod:`~tai42_skeleton.tools.holder_kinds`).

An agent names stored files too, but holds each alone: its files are copied and never rendered, so
what one's text includes is not held. It is no referee, whose ids a delete walks on from; it
answers through :func:`agent_holders_of`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.tools import ReferenceHolder, TemplateDeleteReferee, TemplateRef

from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.holder_kinds import HolderKind

_Held = dict[str, list[ReferenceHolder]]


def _hold(held: _Held, kind: HolderKind, name: str, refs: Iterable[TemplateRef], **locator: Any) -> None:
    """Add to ``held`` one holder per distinct ref of the row ``name``, under the id the ref names."""
    for ref in dict.fromkeys(refs):
        held.setdefault(ref.id, []).append(
            kind.holder(
                name=name,
                locator={"template": ref.id, "site": ref.site, **locator},
                summary=f"{kind.kind} {name!r} names {ref.id!r} at {ref.site}",
            )
        )


def _skeleton_store_configured() -> bool:
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.db.discovery import SKELETON_COMPONENT

    return component_store_configured(SKELETON_COMPONENT)


async def _preset_referee() -> _Held:
    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.reference_check import as_template_ref
    from tai42_skeleton.operations.reference_graph import stored_body_references
    from tai42_skeleton.presets.definition import preset_held_refs
    from tai42_skeleton.template.stored_refs import binding_template_refs

    if not _skeleton_store_configured():
        return {}
    held: _Held = {}
    for name, body in sorted((await instance.app.presets.list_active_bodies()).items()):
        refs = preset_held_refs(body)
        refs += [as_template_ref(ref) for ref in await stored_body_references(name, body) if ref.registry == "template"]
        if body.state_binding is not None:
            refs += binding_template_refs(body.state_binding)
        _hold(held, holder_kinds.PRESET, name, refs)
    return held


async def _hook_referee() -> _Held:
    from tai42_skeleton.hooks.cache import get_hooks_manager
    from tai42_skeleton.operations.reference_graph import kwargs_template_refs
    from tai42_skeleton.template.stored_refs import binding_template_refs, hook_template_refs

    held: _Held = {}
    for name, params in sorted((await get_hooks_manager().list_hooks()).items()):
        refs = hook_template_refs(params)
        if params.state_binding is not None:
            refs += binding_template_refs(params.state_binding)
        if params.target_kind == "tool":
            refs += await kwargs_template_refs(params.target_name, params.tool_kwargs)
        _hold(held, holder_kinds.HOOK, name, refs)
    return held


def schedule_tool_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """A stored schedule's tool arguments: its kwargs without the reserved keys the platform stamps."""
    from tai42_contract.backend.scheduling import SCHEDULE_CADENCE_KEY
    from tai42_kit.utils.schedule_subject import RESERVED_SCHEDULE_PREFIX, SCHEDULE_STATE_BINDING_REQUEST_KEY

    return {
        key: value
        for key, value in kwargs.items()
        if not key.startswith(RESERVED_SCHEDULE_PREFIX)
        and key not in (SCHEDULE_CADENCE_KEY, SCHEDULE_STATE_BINDING_REQUEST_KEY)
    }


async def _schedule_referee() -> _Held:
    from tai42_contract.interactions import ParkableDoorMixin
    from tai42_contract.states import StateBinding
    from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG, SCHEDULE_STATE_BINDING_ARG

    from tai42_skeleton.operations.reference_graph import kwargs_template_refs
    from tai42_skeleton.operations.schedules import stored_schedules
    from tai42_skeleton.template.stored_refs import binding_template_refs, door_contract_template_refs

    held: _Held = {}
    for record in await stored_schedules():
        refs = (
            await kwargs_template_refs(record.target_name, schedule_tool_kwargs(record.kwargs))
            if record.target_kind == "tool"
            else []
        )
        raw_binding = record.kwargs.get(SCHEDULE_STATE_BINDING_ARG)
        if raw_binding is not None:
            refs += binding_template_refs(StateBinding.model_validate(raw_binding))
        raw_contract = record.kwargs.get(SCHEDULE_CONTRACT_ARG)
        if raw_contract is not None:
            refs += door_contract_template_refs(ParkableDoorMixin.model_validate(raw_contract))
        _hold(held, holder_kinds.SCHEDULE, record.name, refs)
    return held


async def _conversation_route_referee() -> _Held:
    from tai42_skeleton.conversations.cache import get_conversations_manager
    from tai42_skeleton.operations.errors import NotSupportedError
    from tai42_skeleton.template.stored_refs import route_template_refs

    try:
        routes, unreadable = await get_conversations_manager().list_routes()
    except NotSupportedError:
        return {}
    if unreadable:
        raise RuntimeError(f"{unreadable} stored conversation route(s) could not be read")
    held: _Held = {}
    for name, route in sorted(routes.items()):
        _hold(held, holder_kinds.CONVERSATION_ROUTE, name, route_template_refs(route))
    return held


async def _conversation_config_referee() -> _Held:
    from tai42_skeleton.operations.reference_graph import stored_target_configs
    from tai42_skeleton.template.stored_refs import binding_template_refs

    held: _Held = {}
    for (target_kind, target_name), config in sorted((await stored_target_configs()).items()):
        if config.state_binding is None:
            continue
        refs = binding_template_refs(config.state_binding)
        _hold(held, holder_kinds.CONVERSATION_CONFIG, target_name, refs, target_kind=target_kind)
    return held


async def _state_declaration_referee() -> _Held:
    from tai42_kit.states.template_refs import declaration_template_refs

    from tai42_skeleton.app import instance
    from tai42_skeleton.states.db import states_store_configured

    if not states_store_configured():
        return {}
    held: _Held = {}
    for decl in sorted(await instance.app._states_service.list_declarations(), key=lambda d: d.name):
        _hold(held, holder_kinds.STATE_DECLARATION, decl.name, declaration_template_refs(decl))
    return held


async def _state_template_referee() -> _Held:
    from tai42_kit.states.template_refs import state_template_template_refs

    from tai42_skeleton.app import instance
    from tai42_skeleton.states.db import states_store_configured

    if not states_store_configured():
        return {}
    held: _Held = {}
    for doc in sorted(await instance.app._states_service.list_templates(), key=lambda d: d.name):
        _hold(held, holder_kinds.STATE_TEMPLATE, doc.name, state_template_template_refs(doc))
    return held


async def _access_control_referee() -> _Held:
    from tai42_skeleton.access_control.management import is_minted_policy
    from tai42_skeleton.access_control.store import access_control_store
    from tai42_skeleton.template.stored_refs import condition_template_refs

    if not _skeleton_store_configured():
        return {}
    held: _Held = {}
    for user_id, body in await access_control_store().list_conditioned_policies():
        kind = holder_kinds.API_KEY if is_minted_policy(body) else holder_kinds.PRINCIPAL
        _hold(held, kind, user_id, condition_template_refs(body.get("condition")))
    return held


async def _role_referee() -> _Held:
    from tai42_skeleton.access_control.roles import role_store
    from tai42_skeleton.template.stored_refs import condition_template_refs

    if not _skeleton_store_configured():
        return {}
    held: _Held = {}
    for role in sorted(await role_store().list_roles(), key=lambda r: r["name"]):
        _hold(held, holder_kinds.ROLE, role["name"], condition_template_refs(role.get("condition")))
    return held


async def _settings_referee() -> _Held:
    from tai42_skeleton.config.service.service import ConfigService
    from tai42_skeleton.operations.reference_check import as_template_ref
    from tai42_skeleton.operations.reference_graph import deployment_settings_references

    settings = await ConfigService.from_app().read_deployment_settings("template_settings_referee")
    held: _Held = {}
    for setting, refs in await deployment_settings_references(settings):
        templates = [as_template_ref(ref) for ref in refs if ref.registry == "template"]
        _hold(held, holder_kinds.SETTING, setting.env_var, templates)
    return held


#: The referees of the policy rows, the roles and the settings: every deployment-wide configuration's
#: holders among their answers (a key's policy row, answered beside a principal's, is no such configuration).
CONFIGURATION_REFEREES: tuple[TemplateDeleteReferee, ...] = (
    _access_control_referee,
    _role_referee,
    _settings_referee,
)

PLATFORM_TEMPLATE_DELETE_REFEREES: tuple[TemplateDeleteReferee, ...] = (
    _preset_referee,
    _hook_referee,
    _schedule_referee,
    _conversation_route_referee,
    _conversation_config_referee,
    _state_declaration_referee,
    _state_template_referee,
    *CONFIGURATION_REFEREES,
)


async def agent_holders_of(ids: frozenset[str]) -> _Held:
    """The agents whose active version pins one of ``ids``, under each id; none for an installed skill's own file."""
    from tai42_contract.storage import directory_prefix

    from tai42_skeleton.marketplace.skill_files import INSTALLED_SKILLS_DIR_ID
    from tai42_skeleton.sessions.template_folders import pinned_folders
    from tai42_skeleton.sessions.template_store import agent_template_store

    installed = directory_prefix(INSTALLED_SKILLS_DIR_ID)
    asked = {file_id for file_id in ids if not file_id.startswith(installed)}
    if not asked or not _skeleton_store_configured():
        return {}
    held: _Held = {}
    for name, (version, body) in sorted((await agent_template_store().list_active()).items()):
        refs = [
            TemplateRef(id=file_id, site=each.label)
            for each, files in pinned_folders(name, version, body)
            for file_id in files
            if file_id in asked
        ]
        _hold(held, holder_kinds.AGENT, name, refs)
    return held


def register_platform_template_delete_referees() -> None:
    """Register the platform's template-delete referees into the epoch being built (a startup and reload handler)."""
    for referee in PLATFORM_TEMPLATE_DELETE_REFEREES:
        tai42_app.storage.register_template_delete_referee(referee)


__all__ = [
    "CONFIGURATION_REFEREES",
    "PLATFORM_TEMPLATE_DELETE_REFEREES",
    "agent_holders_of",
    "register_platform_template_delete_referees",
    "schedule_tool_kwargs",
]
