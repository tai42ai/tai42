"""The one path between a :class:`ConnectionRecord` and the stored connection: its secrets sealed, and opened again.

:func:`sealed_connection` is what every writer hands the store; :func:`open_record` is how every
reader opens what the store answers. An unreadable connection — no key opens it, its secrets do
not parse, or it was sealed for another connector, owner or visibility — is logged by its id and
its cause alone: the readings of one connection raise it, the readings of many leave it out. A
broken ``CONNECTORS_KEK`` is no property of one connection, so every read lets it propagate.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from tai42_contract.connectors.errors import MalformedConnectionIdError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import StoredConnection

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.session_ttl import session_ttl
from tai42_skeleton.connectors.store.redis_pg import token_store

logger = logging.getLogger(__name__)


class ConnectionNotFoundError(KeyError):
    """Missing connection; routers surface as 404.

    Defined here so the persistence helper has no upward dependency on the service
    module.
    """


def session_end(ttl: timedelta) -> datetime:
    """When the session of a connection written now lapses.

    ``ttl``, its connector's session life, from now. Every write resets it, so a regularly-used
    connection behaves like an inactivity window.
    """
    return datetime.now(UTC) + ttl


def sealed_connection(record: ConnectionRecord) -> StoredConnection:
    """``record`` as the store keeps it: its facts, its secrets sealed anew, its session starting now."""
    return StoredConnection(
        facts=record.facts(),
        blob=crypto.encrypt(record.to_sealed_json().encode("utf-8"), aad=record.connection_id),
        session_expires_at=session_end(session_ttl(record.connector_id)),
    )


def open_record(connection: StoredConnection) -> ConnectionRecord:
    """The record of ``connection``; an unreadable one is logged at ERROR and raises."""
    try:
        return _opened(connection)
    except crypto.ConnectorEncryptionConfigError:
        raise
    except Exception as exc:
        logger.error(  # noqa: TRY400 - the id and the cause are the whole fault; the frames are this function's own and add nothing
            "connectors: connection %r cannot be read: %s: %s",
            connection.facts.connection_id,
            type(exc).__name__,
            exc,
        )
        raise


async def load_connection(
    connection_id: str, *, include_expired: bool = False, durable: bool = False
) -> StoredConnection:
    """The connection ``connection_id`` as the store holds it, its secrets unopened.

    ``include_expired`` and ``durable`` are the store's. A malformed ``connection_id`` raises the
    same :class:`ConnectionNotFoundError` an absent one does — no oracle for the id's shape.
    """
    try:
        connection = await token_store().get(connection_id, include_expired=include_expired, durable=durable)
    except MalformedConnectionIdError as exc:
        raise ConnectionNotFoundError(connection_id) from exc
    if connection is None:
        raise ConnectionNotFoundError(connection_id)
    return connection


async def load_as_stored(
    connection_id: str, *, include_expired: bool = False, durable: bool = False
) -> tuple[ConnectionRecord, StoredConnection]:
    """The record of ``connection_id`` and the connection it was opened from, read as :func:`load_connection` does."""
    connection = await load_connection(connection_id, include_expired=include_expired, durable=durable)
    return open_record(connection), connection


async def load_record_with_blob(
    connection_id: str, *, include_expired: bool = False, durable: bool = False
) -> tuple[ConnectionRecord, bytes]:
    """The record of ``connection_id`` and the sealed blob it was opened from, read as :func:`load_connection` does.

    The blob is the compare-and-set handle of a write-back: ``put(expected_blob=...)`` commits
    only where no peer wrote the connection meanwhile.
    """
    record, connection = await load_as_stored(connection_id, include_expired=include_expired, durable=durable)
    return record, connection.blob


async def load_record(connection_id: str, *, include_expired: bool = False, durable: bool = False) -> ConnectionRecord:
    """:func:`load_record_with_blob`'s record alone."""
    record, _ = await load_record_with_blob(connection_id, include_expired=include_expired, durable=durable)
    return record


def _opened(connection: StoredConnection) -> ConnectionRecord:
    facts, blob = connection.facts, connection.blob
    return ConnectionRecord.opened(facts, crypto.decrypt(blob, aad=facts.connection_id) if blob else None)


def open_record_or_none(connection: StoredConnection) -> ConnectionRecord | None:
    """The record of ``connection``; ``None``, logged at WARNING, where this one cannot be read."""
    try:
        return _opened(connection)
    except crypto.ConnectorEncryptionConfigError:
        raise
    except Exception as exc:
        logger.warning(
            "connectors: skipping connection %r, which cannot be read: %s: %s",
            connection.facts.connection_id,
            type(exc).__name__,
            exc,
        )
        return None
