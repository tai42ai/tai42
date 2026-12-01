"""Single canonical decrypt-and-parse path for ConnectionRecord blobs, shared by every caller.

The path is ``store.get`` -> ``crypto.decrypt`` -> ``model_validate_json``, so every
caller shares one error-handling contract.

:func:`load_record` raises :class:`ConnectionNotFoundError` on a missing blob and
re-raises (after logging ERROR) on a decrypt failure; the reads that serve a record beside
its row's slot (:func:`load_all_records`, :func:`load_served_record_or_none`) leave out a
missing or unreadable row. A broken ``CONNECTORS_KEK`` is neither — not a property of one
blob — so every read lets it propagate (unlogged, unswallowed).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from tai42_contract.connectors.errors import MalformedConnectionIdError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import LiveConnection

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.settings import connector_engine_config
from tai42_skeleton.connectors.store import token_store

logger = logging.getLogger(__name__)


def session_expires_at_for(record: ConnectionRecord) -> datetime:
    """Effective session expiry (Redis cache TTL and ``session_expires_at`` column).

    Capped by ``CONNECTORS_MAX_SESSION_TTL``. Resets on every write, so a
    regularly-used connection behaves like an inactivity window.
    """
    return datetime.now(UTC) + connector_engine_config().max_session_ttl


@dataclass(frozen=True)
class ServedRecord:
    """A live connection's decrypted record and its row's ``single`` column, read in one store read."""

    record: ConnectionRecord
    single: bool


class ConnectionNotFoundError(KeyError):
    """Missing connection; routers surface as 404.

    Defined here so the persistence helper has no upward dependency on the service
    module.
    """


async def load_record_with_blob(
    connection_id: str,
    *,
    include_expired: bool = False,
) -> tuple[ConnectionRecord, bytes]:
    """Decrypt + parse, returning the record AND the raw ciphertext it loaded from.

    Raises :class:`ConnectionNotFoundError` on missing.

    The blob is the compare-and-set handle for a refresh write-back: the resolver passes
    it to ``store.put(expected_blob=...)`` so the store commits only if no peer rotated
    the record meanwhile.

    ``include_expired`` is forwarded to ``store.get``: ``False`` for serving reads (expired
    reads as missing), ``True`` ONLY by the doors that reach a lapsed record (the disconnect; a
    slot claim's purge of a lapsed holder; the share's replacement of the deployment's shared one) so
    an expired connection stays loadable.

    A malformed ``connection_id`` surfaces as the same :class:`ConnectionNotFoundError` an
    absent id does — no oracle for the id's shape. The blob is opened by :func:`open_record`.
    """
    try:
        blob = await token_store().get(connection_id, include_expired=include_expired)
    except MalformedConnectionIdError as exc:
        raise ConnectionNotFoundError(connection_id) from exc
    if blob is None:
        raise ConnectionNotFoundError(connection_id)
    return open_record(connection_id, blob), blob


def open_record(connection_id: str, blob: bytes) -> ConnectionRecord:
    """Decrypt + parse the stored ``blob`` of ``connection_id``.

    A decrypt failure logs at ERROR and re-raises; a missing/malformed ``CONNECTORS_KEK``
    propagates unlogged (it raises for every blob, a deployment fault, not this blob's).
    """
    try:
        plain = crypto.decrypt(blob, aad=connection_id)
    except crypto.ConnectorEncryptionConfigError:
        raise
    except Exception:
        logger.error(
            "connectors: connection blob %r failed to decrypt — wrong CONNECTORS_KEK for this blob or a corrupted blob",
            connection_id,
            exc_info=True,
        )
        raise
    return ConnectionRecord.model_validate_json(plain)


async def load_record(connection_id: str, *, include_expired: bool = False) -> ConnectionRecord:
    """Decrypt + parse. Raises :class:`ConnectionNotFoundError` on missing.

    Thin projection of :func:`load_record_with_blob` for read paths that don't need the
    compare-and-set handle.
    """
    record, _ = await load_record_with_blob(connection_id, include_expired=include_expired)
    return record


async def load_all_records() -> list[ServedRecord]:
    """Every stored connection whose session has not lapsed, decrypted beside its row's slot, in the store's order.

    One store read (``live_connections``); an unreadable row is left out of the answer
    (:func:`_open_or_none`).
    """
    return [served for row in await token_store().live_connections() if (served := _served_or_none(row)) is not None]


async def load_served_record_or_none(connection_id: str) -> ServedRecord | None:
    """The live connection ``connection_id`` decrypted beside its row's slot, in one store read (``live_connection``).

    ``None`` where it is missing, lapsed or unreadable (:func:`_open_or_none`), or where
    ``connection_id`` is malformed.
    """
    try:
        row = await token_store().live_connection(connection_id)
    except MalformedConnectionIdError:
        return None
    return None if row is None else _served_or_none(row)


def _served_or_none(row: LiveConnection) -> ServedRecord | None:
    record = _open_or_none(row.connection_id, row.blob)
    return None if record is None else ServedRecord(record=record, single=row.single)


def _open_or_none(connection_id: str, blob: bytes) -> ConnectionRecord | None:
    """Decrypt + parse ``blob``; ``None`` for a blob of this one row that cannot be read.

    For the projections where one bad row must not poison the whole response: a per-blob
    decrypt failure or shape drift skips the row (logged WARNING); a missing/malformed
    ``CONNECTORS_KEK`` raises for EVERY row, so it propagates rather than passing a deployment
    fault off as empty data.
    """
    try:
        plain = crypto.decrypt(blob, aad=connection_id)
        return ConnectionRecord.model_validate_json(plain)
    except crypto.ConnectorEncryptionConfigError:
        raise
    except Exception:
        logger.warning(
            "connectors: skipping unreadable connection %r",
            connection_id,
            exc_info=True,
        )
        return None
