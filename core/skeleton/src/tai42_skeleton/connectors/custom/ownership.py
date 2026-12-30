"""The connector kind's ownership: the feature its acts are asked under, its stored record, its registration.

A change of owner moves the record with everything made under it but its maker's sign-in client, which goes.
"""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND, CustomConnectorRecord
from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.connectors.custom.store import (
    list_custom_connectors,
    read_custom_connector,
    replace_custom_connector,
)
from tai42_skeleton.connectors.store import client_store
from tai42_skeleton.db import SKELETON_COMPONENT


async def stored_connector(connector_id: str) -> CustomConnectorRecord:
    """The custom connector ``connector_id``; an id no record stands under is out of reach."""
    record = await read_custom_connector(connector_id)
    if record is None:
        raise RecordOutOfReachError(CUSTOM_CONNECTOR_KIND, connector_id)
    return record


async def rewrite_connector_ownership(as_read: CustomConnectorRecord, record: CustomConnectorRecord) -> None:
    """Store ``record``, ``as_read`` with its ownership rewritten; a new owner's holds no client of the former's."""
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        await replace_custom_connector(conn, record)
        if record.owner != as_read.owner:
            await client_store.active_client_store().delete_manual(record.connector_id, conn=conn)


async def _read_all() -> list[tuple[str, CustomConnectorRecord]]:
    return [(record.connector_id, record) for record in await list_custom_connectors()]


async def _remove_with_owner(owner: str, connector_ids: Sequence[str]) -> list[str]:
    """Delete each of ``connector_ids`` that is ``owner``'s; answer the ids no connector stands under after it."""
    # The delete reads this module.
    from tai42_skeleton.connectors.custom.delete import remove_connector

    leaving = records_to_remove(owner, connector_ids, await _read_all())
    for record in leaving.values():
        if record is not None:
            await remove_connector(record)
    return list(leaving)


def connector_registration() -> OwnedKindRegistration:
    """The connector kind's registration with the ownership registry."""
    return whole_store_registration(
        CUSTOM_CONNECTOR_KIND,
        read_all=_read_all,
        rewrite=lambda _connector_id, as_read, record: rewrite_connector_ownership(as_read, record),
        remove_with_owner=_remove_with_owner,
        share_route="/api/connectors/{connector_id}/share",
        label=lambda record: record.display_name,
    )


__all__ = ["connector_registration", "rewrite_connector_ownership", "stored_connector"]
