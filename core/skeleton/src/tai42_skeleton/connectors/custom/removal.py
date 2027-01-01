"""The removal of a custom connector: its record goes in one transaction with everything made under it.

Its connections are ended, and its clients, kept listings, servers' settings and tools' overlay rows
removed. After the commit each ended connection is let go of at its service, in the background, and
every worker unmounts the connector.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND, CustomConnectorRecord
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.custom.kept_names import kept_tool_names
from tai42_skeleton.connectors.custom.store import delete_custom_connector
from tai42_skeleton.connectors.custom.validation import declared_type
from tai42_skeleton.connectors.fleet import remount_on_every_worker
from tai42_skeleton.connectors.service.connection_service.ending import (
    ConnectorEnding,
    deleted_text,
    end_connections_on,
    read_ending,
    settle_ended,
)
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.connectors.store.listing_store import forget_connector_listings
from tai42_skeleton.connectors.store.mounted_settings_store import delete_mounted_settings_on
from tai42_skeleton.connectors.store.redis_pg import EndedConnection
from tai42_skeleton.operations.presets.delete import clear_overlay_rows
from tai42_skeleton.versioning.transaction import PgTransaction


async def remove_connector(record: CustomConnectorRecord) -> int:
    """Remove ``record`` as its delete does, for a caller that locked it; returns how many connections it ended."""
    return await _settle(*await _remove(record))


async def _remove(record: CustomConnectorRecord) -> tuple[ConnectorEnding, Sequence[EndedConnection]]:
    connector_id = record.connector_id
    ending = await read_ending(declared_type(record.name, record.type).compile(record))
    async with instance.app.versioning.store.transaction() as tx:
        conn = cast("PgTransaction", tx).conn
        ended = await end_connections_on(conn, ending, deleted_text(record.display_name))
        await client_store.active_client_store().delete_for_connector(connector_id, conn=conn)
        await clear_overlay_rows(await kept_tool_names(record, conn=conn), tx)
        await forget_connector_listings(connector_id, conn=conn)
        await delete_mounted_settings_on(conn, [connector_id])
        if not await delete_custom_connector(conn, connector_id):
            raise RecordOutOfReachError(CUSTOM_CONNECTOR_KIND, connector_id)
    return ending, ended


async def _settle(ending: ConnectorEnding, ended: Sequence[EndedConnection]) -> int:
    await settle_ended(ending, ended)
    await remount_on_every_worker(ending.connector_id)
    return len(ended)


__all__ = ["remove_connector"]
