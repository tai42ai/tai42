"""The connectors a principal reaches through a thing they may use, though not in their own right.

A preset and an agent run under their caller with the tools they hold used with their owner's right, and so
does a preset one of them holds. A hook, a schedule and a route run as their owner, with the owner's connections,
so none of them leads its reader to a connector.
"""

from __future__ import annotations

from collections.abc import Mapping

from tai42_contract.ownership import OwnershipAct
from tai42_contract.presets import PresetBody

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.providers.registry import ConnectorEntry
from tai42_skeleton.operations.reference_graph import ExtractorFaultError, ReferenceShapeError, body_references
from tai42_skeleton.ownership.check import records_permitting_principal
from tai42_skeleton.presets.held_tools import preset_tools
from tai42_skeleton.presets.usable import PresetUses
from tai42_skeleton.sessions.template_reach import named_tools
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.tools.held_names import with_origins
from tai42_skeleton.tools.naming import prefix_holder, served_prefixes


async def connectors_through_things(principal: str, connectors: Mapping[str, ConnectorEntry]) -> set[str]:
    """The ids among ``connectors`` a tool of which a thing ``principal`` may use holds with its owner's right.

    The thing holds it itself or through a preset it holds, each link asked of the holding record's owner.
    """
    prefixes = {prefix: connector_id for connector_id, each in connectors.items() for prefix in served_prefixes(each)}
    uses = await PresetUses.read()
    bodies = await instance.app.presets.list_active_bodies()
    held = await _held_by_agents(principal)
    entered: set[str] = set()
    entering = set(await uses.by(principal))
    owners: dict[str, set[str]] = {}
    while entering or held:
        entered |= entering
        # A preset deleted between the two reads has no body, and holds nothing.
        held += [(uses.ownership[name].owner, await _held_by(bodies[name])) for name in entering if name in bodies]
        entering = set()
        for owner, tools in held:
            for tool in tools:
                preset = instance.app.preset_manager.preset_origin(tool)
                if preset is None:
                    connector_id = prefix_holder(tool, prefixes)
                    if connector_id is not None:
                        owners.setdefault(owner, set()).add(connector_id)
                elif preset not in entered and preset in await uses.by(owner):
                    entering.add(preset)
        held = []
    through: set[str] = set()
    for owner, connector_ids in owners.items():
        through |= connector_ids & (await registry.connectors_usable(owner)).keys()
    return through


async def _held_by_agents(principal: str) -> list[tuple[str, frozenset[str]]]:
    """The owner and the held tool names of each agent ``principal`` may use, its active version's."""
    store = agent_template_store()
    permitted = await records_permitting_principal(principal, await store.list_ownership(), OwnershipAct.USE)
    if not permitted:
        return []
    active = await store.list_active()
    return [
        (ownership.owner, with_origins(named_tools(active[name][1].tools)))
        for name, ownership in permitted
        if name in active
    ]


async def _held_by(body: PresetBody) -> frozenset[str]:
    """The tool names a preset of ``body`` holds; none where what it composes cannot be read, as its run is refused."""
    try:
        return preset_tools(body, await body_references(body))
    except (ReferenceShapeError, ExtractorFaultError):
        return frozenset()


__all__ = ["connectors_through_things"]
