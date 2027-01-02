"""Disconnect a connection: let go of its credential at its service, then delete its record."""

from __future__ import annotations

from tai42_contract.connectors.service import DisconnectResult

from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import load_connection
from tai42_skeleton.connectors.store.redis_pg import token_store

from .letting_go import let_go, vendor_revocation_of


async def disconnect(*, connection_id: str) -> DisconnectResult:
    """Disconnect a connection, lapsed or live: let go of its credential, best-effort, then delete the record.

    Runs under the connection lock so an in-flight reconnect or refresh (which write the record
    under the same lock) cannot write the record back after this disconnect purged it. The delete
    ends the connection whatever the service answered; ``skipped`` is the answer where nothing was
    asked of it.
    """
    async with connection_lock(connection_id):
        connection = await load_connection(connection_id, include_expired=True, durable=True)
        outcome = await let_go(connection)
        await token_store().delete(connection_id)

    return DisconnectResult(
        connection_id=connection_id,
        vendor_revocation="skipped" if outcome is None else vendor_revocation_of(outcome),
        vendor_status=None if outcome is None else outcome.http_status,
    )
