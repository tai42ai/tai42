"""The connectors' mounted servers, read from the installed items and the store."""

import logging

from tai42_contract.connectors.types import CustomConnectorRecord

from tai42_skeleton.connectors.custom import command_record  # noqa: F401 - its load registers how a command record is read
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.custom.store import list_custom_connectors, read_custom_connector
from tai42_skeleton.connectors.managed_listing import MountedServer, mounted_servers_of
from tai42_skeleton.connectors.providers.registry import list_installed_connectors_staged
from tai42_skeleton.connectors.store.listing_store import (
    listing_store_configured,
    read_all_listings,
    read_connector_listings,
)
from tai42_skeleton.connectors.store.mounted_settings_store import read_mounted_settings

# The reads' records log under the name of the boot step that takes the connectors up.
logger = logging.getLogger("tai42_skeleton.app.lifecycle.component_import")


async def _custom_records(connector_id: str | None) -> list[CustomConnectorRecord]:
    if connector_id is None:
        return await list_custom_connectors()
    record = await read_custom_connector(connector_id)
    return [] if record is None else [record]


async def read_mounted_servers(connector_id: str | None = None) -> dict[str, MountedServer]:
    """The connectors' mounted servers, or connector ``connector_id``'s, by title, read now.

    The installed items' connectors are those of the generation the caller's work belongs to; the custom
    ones, the settings and the kept listings are the stored ones. A store that cannot be read raises; with
    none configured there is no custom connector and no server has either of the others. A custom record
    its type cannot make a connector of is left out, logged at ERROR: every other connector is served.
    """
    installed = [
        connector for connector in list_installed_connectors_staged() if connector_id in (None, connector.descriptor.id)
    ]
    records = await _custom_records(connector_id)
    if not installed and not records:
        return {}
    settings, listings = [], []
    if listing_store_configured():
        settings = await read_mounted_settings(connector_id)
        listings = await (read_all_listings() if connector_id is None else read_connector_listings(connector_id))
    settings_of = {(row.connector_id, row.sub_service): row for row in settings}
    kept_of = {(kept.connector_id, kept.title): kept for kept in listings}

    servers: dict[str, MountedServer] = {}
    for connector in installed:
        servers |= mounted_servers_of(connector, settings_of, kept_of)
    for record in records:
        try:
            servers |= mounted_servers_of(custom_connector_entry(record), settings_of, kept_of)
        except Exception:
            logger.exception("custom connector %s is not served", record.connector_id)
    return servers
