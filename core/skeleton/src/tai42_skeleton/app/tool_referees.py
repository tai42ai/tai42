"""The platform's referees: the in-house holders of a name a rename moves or a delete removes.

Armed skeleton-side at boot and every reload, on the rename and the delete seam alike, through
the same public seams plugins use. Asked once for every tool name an action moves or removes,
each referee answers, keyed by name, one :class:`~tai42_contract.tools.ReferenceHolder` per live
reference its store still has on that name: a schedule firing it or naming it in its arguments, a
hook targeting it or naming it in its arguments, a conversation route pointing at it, a
conversation config of it, an agent template or a publication listing it, a sub-MCP app serving
it, a parked interaction whose resume continuation is it, a pending state save under it or with a
deferred call of it still to run, state records keyed under it as a ``tool`` subject target, or a
media conversion by it. A referee is asked a set of names and cannot tell a preset from its
branches, so each holder's summary names the tool it holds. The settings and the tool-extensions
map are not referees: they are the holder gather's own legs over the configuration it judges
(:class:`~tai42_skeleton.operations.holders.JudgedConfig`).
Every referee only reads (the previews and the unpick check of a config write call them). An
empty answer is no objection; a raising referee fails the gate loudly: an unreadable holder
store must never let a stranding rename or delete through.

A store whose records name things of other owned kinds answers a delete of each such kind through a
referee of its own, registered for that kind: a schedule, a hook and a conversation route for the
agent templates and the sessions they target, a route for the stored files its expressions name, the
connections for the connector they are of and for a shared one of them, an agent template, a
custom connector and a publication for the sandbox profile they name, a custom connector for the
variables it reads.
A name is unique within its kind alone, so each answers only for records naming a thing of its kind.

The feature-OFF case is not an error: a referee whose backing store is unconfigured has no
holders and returns an empty answer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.backend.scheduling import ScheduleRecord
from tai42_contract.connectors.models import CONNECTION_KIND
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.hooks.models import HookParams
from tai42_contract.ownership.kinds import KindNoun
from tai42_contract.publications import PublicationSettings
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, SESSION_KIND, AgentTemplateBody
from tai42_contract.tools import ReferenceHolder
from tai42_contract.variables import VARIABLE_KIND

from tai42_skeleton.media_formats.referees import media_conversion_referee
from tai42_skeleton.storage.ownership import FILE_KIND
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.holder_kinds import HolderKind


def _by_name(pairs: Iterable[tuple[str, ReferenceHolder]]) -> dict[str, list[ReferenceHolder]]:
    """``(held name, holder)`` pairs grouped by held name, each group in the pairs' order."""
    holders: dict[str, list[ReferenceHolder]] = {}
    for name, holder in pairs:
        holders.setdefault(name, []).append(holder)
    return holders


async def _argument_holders(
    kind: HolderKind, name: str, target: str, kwargs: Mapping[str, Any], names: frozenset[str]
) -> list[tuple[str, ReferenceHolder]]:
    """``(held name, holder)`` per place the arguments ``name`` calls tool ``target`` with name one of ``names``."""
    from tai42_skeleton.operations.reference_graph import kwargs_references

    held: list[tuple[str, ReferenceHolder]] = []
    for ref in dict.fromkeys(await kwargs_references(target, dict(kwargs), "tool_kwargs")):
        if ref.registry != "tool" or ref.name not in names:
            continue
        if ref.site is None:
            raise RuntimeError(f"{kind.kind} {name!r} names tool {ref.name!r} at no site")
        holder = kind.holder(
            name=name,
            locator={"site": ref.site},
            summary=f"{kind.kind} {name!r} names {ref.name!r} at {ref.site}",
        )
        held.append((ref.name, holder))
    return held


async def _schedules_targeting(kind: ConversationTargetKind) -> list[ScheduleRecord]:
    """Every schedule that fires a target of ``kind``, a paused one too: it is resumable, so it still holds its target.

    A schedule is found by its target whatever its own name is.
    """
    from tai42_skeleton.operations.schedules import stored_schedules

    return [record for record in await stored_schedules() if record.target_kind == kind]


def _schedule_target_holders(
    schedules: Iterable[ScheduleRecord], names: frozenset[str]
) -> list[tuple[str, ReferenceHolder]]:
    """``(target name, holder)`` per schedule of ``schedules`` that fires one of ``names``."""
    return [
        (
            record.target_name,
            holder_kinds.SCHEDULE.holder(
                name=record.name, summary=f"schedule {record.name!r} fires {record.target_name!r}"
            ),
        )
        for record in schedules
        if record.target_name in names
    ]


async def _schedule_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    # The arguments a schedule fires its tool with can name further tools.
    from tai42_skeleton.app.template_delete_referees import schedule_tool_kwargs

    held: list[tuple[str, ReferenceHolder]] = []
    for record in await _schedules_targeting("tool"):
        held += _schedule_target_holders([record], names)
        kwargs = schedule_tool_kwargs(record.kwargs)
        held += await _argument_holders(holder_kinds.SCHEDULE, record.name, record.target_name, kwargs, names)
    return _by_name(held)


async def _schedule_agent_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(_schedule_target_holders(await _schedules_targeting("agent"), names))


async def _schedule_session_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(_schedule_target_holders(await _schedules_targeting("session"), names))


async def _hooks_targeting(kind: ConversationTargetKind) -> list[HookParams]:
    """Every hook that reaches a target of ``kind``."""
    from tai42_skeleton.hooks.cache import get_hooks_manager

    hooks = await get_hooks_manager().list_hooks()
    return [params for params in hooks.values() if params.target_kind == kind]


def _hook_target_holders(hooks: Iterable[HookParams], names: frozenset[str]) -> list[tuple[str, ReferenceHolder]]:
    """``(target name, holder)`` per hook of ``hooks`` that targets one of ``names``."""
    return [
        (
            params.target_name,
            holder_kinds.HOOK.holder(name=params.name, summary=f"hook {params.name!r} targets {params.target_name!r}"),
        )
        for params in hooks
        if params.target_name in names
    ]


async def _hook_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    held: list[tuple[str, ReferenceHolder]] = []
    for params in await _hooks_targeting("tool"):
        held += _hook_target_holders([params], names)
        held += await _argument_holders(holder_kinds.HOOK, params.name, params.target_name, params.tool_kwargs, names)
    return _by_name(held)


async def _hook_agent_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(_hook_target_holders(await _hooks_targeting("agent"), names))


async def _hook_session_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(_hook_target_holders(await _hooks_targeting("session"), names))


async def _route_target_holders(
    kind: ConversationTargetKind, names: frozenset[str]
) -> dict[str, list[ReferenceHolder]]:
    """The routes targeting one of ``names``, a target of ``kind``, keyed by the target's name."""
    from tai42_skeleton.operations.reference_graph import stored_routes

    routes, unreadable = await stored_routes()
    if unreadable:
        raise RuntimeError(f"{unreadable} stored conversation route(s) could not be read")
    return _by_name(
        (
            route.target_name,
            holder_kinds.CONVERSATION_ROUTE.holder(
                name=route.route_name,
                summary=f"conversation route {route.route_name!r} targets {route.target_name!r}",
            ),
        )
        for route in sorted(routes.values(), key=lambda route: route.route_name)
        if route.target_kind == kind and route.target_name in names
    )


async def _conversation_route_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return await _route_target_holders("tool", names)


async def _conversation_route_agent_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return await _route_target_holders("agent", names)


async def _conversation_route_session_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return await _route_target_holders("session", names)


async def _conversation_route_file_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.app.template_delete_referees import _conversation_route_referee as route_file_holders

    return {file_id: holders for file_id, holders in (await route_file_holders()).items() if file_id in names}


async def _connector_connections_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """How many connections of each custom connector of ``names``, none revoked, others than its owner hold."""
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.connectors.custom.store import custom_connectors_ownership
    from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
    from tai42_skeleton.db.discovery import SKELETON_COMPONENT

    if not component_store_configured(SKELETON_COMPONENT):
        return {}
    owners = {connector_id: each.owner for connector_id, each in await custom_connectors_ownership()}
    held = await RedisPgConnectorTokenStore().standing_counts(sorted(names & owners.keys()))
    holders: dict[str, list[ReferenceHolder]] = {}
    for connector_id, by_owner in sorted(held.items()):
        count = sum(each for owner, each in by_owner.items() if owner != owners[connector_id])
        if count:
            noun = CONNECTION_KIND.noun.one if count == 1 else CONNECTION_KIND.noun.many
            holders[connector_id] = [
                holder_kinds.CONNECTION.holder(
                    name=connector_id, locator={"count": count}, summary=f"{count} {noun} of others"
                )
            ]
    return holders


async def _shared_connection_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """Who uses each shared connection of ``names`` that is not revoked, told in one line."""
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.connectors.providers.registry import get_connector
    from tai42_skeleton.connectors.store.redis_pg import token_store
    from tai42_skeleton.db.discovery import SKELETON_COMPONENT

    if not component_store_configured(SKELETON_COMPONENT):
        return {}

    def noun_of(connector_id: str) -> KindNoun:
        try:
            return get_connector(connector_id).descriptor.noun
        except KeyError:
            # The connection outlives its connector's item; it is called by the noun of every connection.
            return CONNECTION_KIND.noun

    return _by_name(
        (
            facts.connection_id,
            holder_kinds.CONNECTION.holder(
                name=facts.connection_id,
                summary=f"everyone without another {noun_of(facts.connector_id).one}, and whoever names it",
            ),
        )
        for facts in (connection.facts for connection in await token_store().live_connections())
        if facts.connection_id in names and facts.shared and facts.state != "revoked"
    )


async def _conversation_config_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.operations.reference_graph import stored_target_configs

    return _by_name(
        (
            name,
            holder_kinds.CONVERSATION_CONFIG.holder(
                name=name, locator={"target_kind": kind}, summary=f"conversation config of tool {name!r}"
            ),
        )
        for kind, name in sorted(await stored_target_configs())
        if kind == "tool" and name in names
    )


async def _active_agents() -> list[tuple[str, AgentTemplateBody]]:
    """Each agent's name and active version, the only one that holds a name, in name order."""
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.db.discovery import SKELETON_COMPONENT
    from tai42_skeleton.sessions.template_store import agent_template_store

    if not component_store_configured(SKELETON_COMPONENT):
        return []
    return [(agent, body) for agent, (_version, body) in sorted((await agent_template_store().list_active()).items())]


async def _agent_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    # A pattern among an agent's tools selects whatever is bound at the time, so it holds no name.
    from tai42_contract.sessions import is_tool_pattern

    return _by_name(
        (tool, holder_kinds.AGENT.holder(name=agent, summary=f"agent {agent!r} lists {tool!r} among its tools"))
        for agent, body in await _active_agents()
        if isinstance(body.tools, list)
        for tool in dict.fromkeys(body.tools)
        if tool in names and not is_tool_pattern(tool)
    )


async def _agent_profile_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(
        (
            body.sandbox_profile,
            holder_kinds.AGENT.holder(
                name=agent, summary=f"agent {agent!r} runs under sandbox profile {body.sandbox_profile!r}"
            ),
        )
        for agent, body in await _active_agents()
        if body.sandbox_profile is not None and body.sandbox_profile in names
    )


async def _connector_profile_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.connectors.custom.store import list_custom_connectors

    return _by_name(
        (
            record.sandbox_profile,
            holder_kinds.CUSTOM_CONNECTOR.holder(
                name=record.connector_id,
                summary=f"connector {record.display_name!r} runs under sandbox profile {record.sandbox_profile!r}",
            ),
        )
        for record in await list_custom_connectors()
        if record.sandbox_profile is not None and record.sandbox_profile in names
    )


async def _settings_of_publications() -> list[tuple[str, PublicationSettings]]:
    """Each publication's name and settings, in name order; one with the defaults holds no name and may be absent."""
    from tai42_kit.db import component_store_configured

    from tai42_skeleton.db.discovery import SKELETON_COMPONENT
    from tai42_skeleton.publications.settings_store import publication_settings_store

    if not component_store_configured(SKELETON_COMPONENT):
        return []
    return [(publication, row.settings) for publication, row in (await publication_settings_store().all()).items()]


async def _publication_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(
        (
            tool,
            holder_kinds.PUBLICATION.holder(
                name=publication, summary=f"publication {publication!r} lists {tool!r} among its tools"
            ),
        )
        for publication, settings in await _settings_of_publications()
        for tool in dict.fromkeys(settings.tools)
        if tool in names
    )


async def _publication_profile_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return _by_name(
        (
            settings.sandbox_profile,
            holder_kinds.PUBLICATION.holder(
                name=publication,
                summary=f"publication {publication!r} runs under sandbox profile {settings.sandbox_profile!r}",
            ),
        )
        for publication, settings in await _settings_of_publications()
        if settings.sandbox_profile is not None and settings.sandbox_profile in names
    )


async def _connector_variable_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.connectors.custom.record import names_held
    from tai42_skeleton.connectors.custom.store import list_custom_connectors
    from tai42_skeleton.connectors.custom.validation import declared_type

    return _by_name(
        (
            variable,
            holder_kinds.CUSTOM_CONNECTOR.holder(
                name=record.connector_id, summary=f"connector {record.display_name!r} reads variable {variable!r}"
            ),
        )
        for record in await list_custom_connectors()
        for variable in names_held(record, declared_type(record.name, record.type), "variables")
        if variable in names
    )


async def _sub_mcp_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_skeleton.sub_mcp.store import get_sub_mcp_store

    routes = await get_sub_mcp_store().list_routes()
    return _by_name(
        (tool, holder_kinds.SUB_MCP_APP.holder(name=slug, summary=f"sub-MCP app {slug!r} serves {tool!r}"))
        for slug, route in sorted(routes.items())
        for tool in dict.fromkeys(route.tools)
        if tool in names
    )


async def _parked_interaction_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient

    from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
    from tai42_skeleton.interactions.store import InteractionStore

    if not interactions_store_configured():
        return {}
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        # BOTH live holder indices, each walked in FULL (never the capped list_pending):
        # an OPEN park still in pending:expiry, AND an answered/expired park whose durable
        # continuation-due record the reaper still re-fires as run_tool(<tool>). A park
        # resolves out of the first index into the second on answer/expiry, so a rename or delete
        # landing in that window would strand the continuation unless both are counted.
        parked = Counter(tool for tool in await store.parked_continuation_tools(r) if tool in names)
        due = Counter(tool for tool in await store.continuation_due_tools(r) if tool in names)
    holders: dict[str, list[ReferenceHolder]] = {}
    for name in sorted(names):
        held: list[ReferenceHolder] = []
        if open_count := parked[name]:
            parks = "park" if open_count == 1 else "parks"
            held.append(
                holder_kinds.PARKED_INTERACTIONS.holder(
                    name=name,
                    locator={"count": open_count},
                    summary=f"{open_count} parked interaction {parks} resuming into {name!r}",
                )
            )
        if due_count := due[name]:
            continuations = "continuation" if due_count == 1 else "continuations"
            held.append(
                holder_kinds.ANSWERED_CONTINUATIONS.holder(
                    name=name,
                    locator={"count": due_count},
                    summary=f"{due_count} answered {continuations} awaiting redelivery into {name!r}",
                )
            )
        if held:
            holders[name] = held
    return holders


async def _states_referee(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    # A ``tool`` target renamed or deleted would strand every state record keyed under it — the
    # subject scope ``(tool, <name>)`` no longer names a live target — and every pending
    # save still outstanding under it; a save whose deferred call of the tool has not run would
    # fail at that call. A read: nothing is applied, so the preview and the gate see the same
    # holders. Every asked name is read in the same three statements. Feature-off
    # (the states component's database unbound) holds none.
    from tai42_skeleton.states.db import states_store_configured
    from tai42_skeleton.states.outbox.keys import target_key
    from tai42_skeleton.states.outbox.target_lines import save_under_target_line
    from tai42_skeleton.states.store.store import PostgresStatesStore

    if not states_store_configured():
        return {}
    store = PostgresStatesStore()
    ordered = sorted(names)
    outstanding = await store.outbox_outstanding_on_targets([target_key("tool", name) for name in ordered])
    waiting = await store.outbox_calls_waiting_on(ordered)
    counts = await store.count_records_for_targets("tool", ordered)
    holders: dict[str, list[ReferenceHolder]] = {}
    for name in ordered:
        where = f"target tool/{name}"
        key = target_key("tool", name)
        held = [
            holder_kinds.PENDING_SAVE.holder(
                name=str(row_id),
                locator={"status": status},
                summary=save_under_target_line(row_id, status, where),
            )
            for row_id, status, _keys, row_targets in outstanding
            if key in row_targets
        ]
        held += [
            holder_kinds.PENDING_SAVE.holder(
                name=str(row_id),
                locator={"status": status},
                summary=f"pending state save {row_id} ({status}) has yet to run its deferred call of {name!r}",
            )
            for row_id, status, tool in waiting
            if tool == name
        ]
        count = counts.get(name, 0)
        if count:
            records = "record" if count == 1 else "records"
            held.append(
                holder_kinds.STATE_RECORDS.holder(
                    name=name,
                    locator={"count": count},
                    summary=f"{count} state {records} under target tool/{name}",
                )
            )
        if held:
            holders[name] = held
    return holders


#: The referees of the schedules and the hooks that call a tool or name it in their arguments.
AUTOMATION_TOOL_REFEREES = (_schedule_referee, _hook_referee)


def register_platform_tool_referees() -> None:
    """Arm the platform-internal referees on the live app's referee collections.

    A startup/reload handler (the collections are reset each ``start()``, so this re-arms
    every epoch). A referee of tool names is armed on the rename and the delete seam, one of another
    owned kind's names on the delete seam, for that kind.
    """
    for referee in (
        *AUTOMATION_TOOL_REFEREES,
        _conversation_route_referee,
        _conversation_config_referee,
        _agent_referee,
        _publication_referee,
        _sub_mcp_referee,
        _parked_interaction_referee,
        _states_referee,
        media_conversion_referee,
    ):
        tai42_app.tools.register_rename_referee(referee)
        tai42_app.tools.register_delete_referee(referee)
    for referee, kind in (
        (_schedule_agent_referee, AGENT_TEMPLATE_KIND),
        (_schedule_session_referee, SESSION_KIND),
        (_hook_agent_referee, AGENT_TEMPLATE_KIND),
        (_hook_session_referee, SESSION_KIND),
        (_conversation_route_agent_referee, AGENT_TEMPLATE_KIND),
        (_conversation_route_session_referee, SESSION_KIND),
        (_conversation_route_file_referee, FILE_KIND),
        (_connector_connections_referee, CUSTOM_CONNECTOR_KIND),
        (_shared_connection_referee, CONNECTION_KIND),
        (_agent_profile_referee, SANDBOX_PROFILE_KIND),
        (_connector_profile_referee, SANDBOX_PROFILE_KIND),
        (_publication_profile_referee, SANDBOX_PROFILE_KIND),
        (_connector_variable_referee, VARIABLE_KIND),
    ):
        tai42_app.tools.register_delete_referee(referee, kind.key)
