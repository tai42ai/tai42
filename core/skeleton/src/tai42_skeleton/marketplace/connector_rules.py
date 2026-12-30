"""The connector rules an install holds a plugin to, and the end of the connectors an uninstalled plugin shipped.

At install: one key, one home (a connector field is never also a setting), and a ``uses_connector``
naming a connector an installed item ships (or one the same plugin ships). At uninstall: what lets
go of each shipped connector's connections is read before the manifest is written
(:func:`read_connector_ends`); once it is written, the connections are revoked and what the
deployment kept for the connector is deleted (:func:`end_connectors`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.connectors.providers import ConnectorDescriptor
from tai42_contract.plugins import PluginSpec
from tai42_kit.plugins import value_home_refusals

from tai42_skeleton.connectors.managed_listing import mounted_title
from tai42_skeleton.connectors.service.connection_service.ending import (
    ConnectorEnding,
    deleted_text,
    end_connections,
    read_ending,
)
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.listing_store import forget_kept_listings, read_kept_listing
from tai42_skeleton.connectors.store.mounted_settings_store import delete_mounted_settings, read_mounted_settings
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.marketplace.errors import ConnectorDeclarationError
from tai42_skeleton.marketplace.provides import connector_display_name, shipped_connector_ids
from tai42_skeleton.tool_meta.store import tool_meta_store
from tai42_skeleton.tools.binding.branch import branch_names
from tai42_skeleton.tools.naming import normalized_name


def installed_connector_ids(manifest_dict: Mapping[str, Any]) -> set[str]:
    """The ids of the connectors the installed items ship, read off the manifest's ``connectors`` list."""
    entries = manifest_dict.get("connectors")
    if not isinstance(entries, list):
        return set()
    return {
        connector["id"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(connector := entry.get("connector"), dict) and "id" in connector
    }


def refuse_connector_declarations(spec: PluginSpec, manifest_dict: Mapping[str, Any]) -> None:
    """Raise :class:`ConnectorDeclarationError` for a key in two homes or a connector used that no item ships."""
    refusals = value_home_refusals(spec)
    shipped = installed_connector_ids(manifest_dict) | set(shipped_connector_ids(spec))
    refusals.extend(
        f"plugin item {item.name}: uses_connector {item.uses_connector} names no connector an installed item ships"
        for item in spec.provides
        if item.uses_connector is not None and item.uses_connector not in shipped
    )
    if refusals:
        raise ConnectorDeclarationError("; ".join(refusals))


@dataclass(frozen=True)
class ConnectorEnd:
    """A connector the uninstall ends: its declaration, its name, and what lets go of its connections."""

    connector: ConnectorDescriptor
    display_name: str
    ending: ConnectorEnding


async def count_connections(spec: PluginSpec) -> list[dict[str, Any]]:
    """Of each connector ``spec`` ships: its id, its noun, and how many connections its end revokes."""
    shipped = [item.connector for item in spec.provides if item.connector is not None]
    if not shipped:
        return []
    held = Counter(
        connection.facts.connector_id
        for connection in await RedisPgConnectorTokenStore().list_all_including_expired()
        if connection.facts.state != "revoked"
    )
    return [
        {"connector_id": connector.id, "noun": connector.noun.model_dump(), "connections": held[connector.id]}
        for connector in shipped
    ]


async def read_connector_ends(spec: PluginSpec) -> list[ConnectorEnd]:
    """What the uninstall of ``spec`` ends each connector it ships with, read before the manifest is written."""
    return [
        ConnectorEnd(item.connector, connector_display_name(spec, item), await read_ending(item.connector))
        for item in spec.provides
        if item.connector is not None
    ]


async def end_connectors(ends: Sequence[ConnectorEnd], *, wait: bool) -> list[dict[str, Any]]:
    """End each connector of ``ends``, gone from the manifest, and answer the receipt's row of each.

    Its connections are revoked, then its tools' overlay rows, its clients, its servers' settings and
    their kept listings are deleted. ``wait`` is :func:`end_connections`'s: whether the vendors'
    answers are written before this returns.
    """
    ended = []
    for end in ends:
        connector = end.connector
        revoked = await end_connections(end.ending, deleted_text(end.display_name), wait=wait)
        # The overlay rows are found by the kept listings and the settings, so they go before both.
        await _delete_overlay_rows(connector)
        await client_store.active_client_store().delete_for_connector(connector.id)
        await delete_mounted_settings([connector.id])
        await forget_kept_listings([mounted_title(connector, sub_service) for sub_service in connector.sub_services])
        ended.append(
            {
                "connector_id": connector.id,
                "display_name": end.display_name,
                "noun": connector.noun.model_dump(),
                "revoked_connections": revoked,
            }
        )
    return ended


async def _delete_overlay_rows(connector: ConnectorDescriptor) -> None:
    """Delete the catalog's overlay row of each tool ``connector``'s servers listed, and of its branches."""
    extensions = {row.sub_service: row.extensions for row in await read_mounted_settings(connector.id)}
    for sub_service in connector.sub_services:
        title = mounted_title(connector, sub_service)
        kept = await read_kept_listing(title)
        if kept is None:
            continue
        combos = extensions.get(sub_service, {})
        for tool in kept.tools:
            name = normalized_name(title, tool.name)
            for row in (name, *sorted(branch_names(name, combos.get(tool.name, [])))):
                await tool_meta_store().delete_meta(row)
