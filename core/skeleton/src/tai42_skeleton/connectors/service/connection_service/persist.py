"""The encrypted connection write, its slot, and the errors a write refuses with."""

from __future__ import annotations

from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.store import ConnectionSlot, ConnectionSlotTakenError

from tai42_skeleton.connectors.oauth import crypto
from tai42_skeleton.connectors.service import connection_service as _svc
from tai42_skeleton.connectors.store.persistence import session_expires_at_for

from .disconnect import purge_lapsed_slot_holder


class ConcurrentConnectionUpdateError(ConnectorError):
    """A read-modify-write lost its compare-and-set.

    A concurrent writer rotated the stored record between this operation's load and its persist.
    Nothing was written — the caller should re-read the connection and retry
    the operation against its current state.
    """

    def __init__(self, connection_id: str):
        """Build the error naming the ``connection_id`` that was modified concurrently."""
        super().__init__(
            f"connection {connection_id} was modified concurrently; "
            f"nothing was written — re-read the connection and retry"
        )
        self.connection_id = connection_id


def slot_of(record: ConnectionRecord) -> ConnectionSlot:
    """The store slot of ``record``: arbitrated where its connector is ``one``."""
    single = _svc.get_connector(record.connector_id).cardinality == "one"
    return ConnectionSlot(
        connector_id=record.connector_id, owner=record.owner, visibility=record.visibility, single=single
    )


def private_slot_conflict(connector_id: str) -> ConnectionConflictError:
    """The ``409`` a principal's held private slot of a ``one`` connector answers."""
    return ConnectionConflictError(f"you already have a connection for {connector_id}; reconnect or disconnect it")


async def _persist(
    record: ConnectionRecord,
    *,
    create_only: bool = False,
    expected_blob: bytes | None = None,
    slot: ConnectionSlot | None = None,
) -> None:
    """Encrypt the record and write it through the token store.

    ``expected_blob`` is the ciphertext the read-modify-write loaded from; the store commits only if
    the stored blob still equals it (atomic compare-and-set). A CAS miss means a concurrent writer
    rotated the record — possibly including a rotated refresh token — so overwriting would corrupt
    it; raise :class:`ConcurrentConnectionUpdateError` instead. An insert writes the record's slot;
    a compare-and-set writes ``slot`` where given and keeps the stored one otherwise. A write of a
    ``single`` private slot claims it: its owner's lapsed holder is removed first
    (:func:`purge_lapsed_slot_holder`), the same removal the disconnect runs. A held private slot
    raises its ``409``; a held shared slot raises :class:`ConnectionSlotTakenError` to the share,
    which replaces its holder.
    """
    blob = crypto.encrypt(record.to_storage_json().encode("utf-8"), aad=record.connection_id)
    write_slot = slot if expected_blob is not None else slot_of(record)
    if write_slot is not None and write_slot.single and write_slot.visibility == "private":
        await purge_lapsed_slot_holder(write_slot, claimant=record.connection_id)
    try:
        committed = await _svc.token_store().put(
            record.connection_id,
            blob,
            create_only=create_only,
            expected_blob=expected_blob,
            session_expires_at=session_expires_at_for(record),
            slot=write_slot,
        )
    except ConnectionSlotTakenError as exc:
        if exc.slot.visibility == "shared":
            raise
        raise private_slot_conflict(exc.slot.connector_id) from exc
    if expected_blob is not None and not committed:
        raise ConcurrentConnectionUpdateError(record.connection_id)
