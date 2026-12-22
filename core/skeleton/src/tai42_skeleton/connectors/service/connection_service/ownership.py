"""The connection kind's ownership registration: listed from every durable row, its owner rewritten in place."""

from __future__ import annotations

from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionRecord
from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.connectors.service import connection_service as _svc
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, open_record
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from .persist import _persist, slot_of

#: The role-gated feature a connection's reads and acts are asked under.
CONNECTION_FEATURE = "connections"


async def _read_all() -> list[tuple[str, ConnectionRecord]]:
    """Every connection by its id, lapsed ones included; a row that cannot be opened raises."""
    rows = await RedisPgConnectorTokenStore().list_all_including_expired()
    return [(row.connection_id, open_record(row.connection_id, row.encrypted_blob)) for row in rows]


async def _rewrite(connection_id: str, as_read: ConnectionRecord, new: ConnectionRecord) -> None:
    """Store ``new`` as the connection ``connection_id`` where it is still ``as_read``, under its lock.

    The row's slot is written from ``new``, so the store's owner column follows the record's.
    """
    async with _svc.connection_lock(connection_id):
        try:
            record, blob = await _svc.load_record_with_blob(connection_id, include_expired=True)
        except ConnectionNotFoundError:
            raise RecordOutOfReachError(CONNECTION_KIND, connection_id) from None
        if record != as_read:
            raise RecordOutOfReachError(CONNECTION_KIND, connection_id)
        await _persist(new, expected_blob=blob, slot=slot_of(new))


def connection_registration() -> OwnedKindRegistration:
    """The connection kind's registration with the ownership registry; a connection goes with no account's removal."""
    return whole_store_registration(CONNECTION_KIND, read_all=_read_all, rewrite=_rewrite)
