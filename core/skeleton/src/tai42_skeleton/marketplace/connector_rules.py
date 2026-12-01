"""The connector rules an install and an uninstall hold a plugin to.

At install: one key, one home (a connector field is never also a setting), and a ``uses_connector``
naming a connector an installed item ships (or one the same plugin ships). At uninstall: a plugin
whose items ship a connector is refused while a ``connected`` or ``expired`` connection of it
exists; nothing of the connections is purged and no vendor is called, and the vendor app of each
connector it shipped and the kept listings of its managed entries go once its entries are out of the
manifest, before its row is dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tai42_contract.plugins import PluginSpec
from tai42_kit.plugins import value_home_refusals

from tai42_skeleton.connectors.service.managed_entries import managed_title
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.listing_store import forget_kept_listings
from tai42_skeleton.connectors.store.persistence import load_all_records
from tai42_skeleton.marketplace.errors import ConnectorDeclarationError, ConnectorInUseError
from tai42_skeleton.marketplace.provides import shipped_connector_ids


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


def _in_use_counts(connector_ids: Iterable[str], records: Iterable[Any]) -> dict[str, int]:
    wanted = set(connector_ids)
    counts: dict[str, int] = {}
    for record in records:
        if record.connector_id in wanted and record.state in ("connected", "expired"):
            counts[record.connector_id] = counts.get(record.connector_id, 0) + 1
    return counts


async def refuse_connectors_in_use(spec: PluginSpec) -> None:
    """Raise :class:`ConnectorInUseError` while a connector the spec ships has a connection in use."""
    connector_ids = shipped_connector_ids(spec)
    if not connector_ids:
        return
    counts = _in_use_counts(connector_ids, [served.record for served in await load_all_records()])
    if counts:
        raise ConnectorInUseError(
            "; ".join(
                f"connector {connector_id} has {count} connection(s) in use; disconnect them first"
                for connector_id, count in counts.items()
            )
        )


async def forget_vendor_apps(spec: PluginSpec) -> None:
    """Delete the vendor app — every stored client — of each connector the uninstalled ``spec`` shipped."""
    store = client_store.active_client_store()
    for connector_id in shipped_connector_ids(spec):
        await store.delete_for_connector(connector_id)


async def forget_managed_listings(spec: PluginSpec) -> None:
    """Delete the kept listing of every managed entry the uninstalled ``spec``'s items wrote."""
    await forget_kept_listings(
        [
            managed_title(item.name, sub_service)
            for item in spec.provides
            if item.connector is not None
            for sub_service in item.connector.sub_services
        ]
    )
