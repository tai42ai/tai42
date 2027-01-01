"""The connection kind's ownership registration: listed from every durable row, its owner rewritten in place."""

from __future__ import annotations

from tai42_contract.connectors.models import CONNECTION_KIND, ConnectionFacts
from tai42_contract.ownership import OwnedKindRegistration, OwnedRecord, RecordOutOfReachError
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_record_with_blob
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from .persist import _persist


def connection_label(facts: ConnectionFacts) -> str:
    """What a list and a notification call the connection: its service, and its account where it has one."""
    if facts.account_identity is None:
        return facts.connector_display_name
    return f"{facts.connector_display_name} · {facts.account_identity}"


async def _read_all() -> list[tuple[str, ConnectionFacts]]:
    """Every connection's facts by its id, lapsed ones included; no secret is opened."""
    rows = await RedisPgConnectorTokenStore().list_all_including_expired()
    return [(row.facts.connection_id, row.facts) for row in rows]


async def _rewrite(connection_id: str, as_read: ConnectionFacts, new: ConnectionFacts) -> None:
    """Write the ownership of ``new`` on the connection ``connection_id``, under its lock.

    The rest of the record is kept as it stands: a token refresh writes it without the ownership's
    lock. An ownership no longer ``as_read``'s is out of reach. The secrets are sealed again with
    the facts, which they are bound to.
    """
    fields = OwnedRecord.model_fields
    async with connection_lock(connection_id):
        try:
            record, blob = await load_record_with_blob(connection_id, include_expired=True, durable=True)
        except ConnectionNotFoundError:
            raise RecordOutOfReachError(CONNECTION_KIND, connection_id) from None
        if any(getattr(record, field) != getattr(as_read, field) for field in fields):
            raise RecordOutOfReachError(CONNECTION_KIND, connection_id)
        await _persist(record.rewritten({field: getattr(new, field) for field in fields}), expected_blob=blob)


def connection_registration() -> OwnedKindRegistration:
    """The connection kind's registration with the ownership registry; a connection goes with no account's removal."""
    return whole_store_registration(CONNECTION_KIND, read_all=_read_all, rewrite=_rewrite, label=connection_label)
