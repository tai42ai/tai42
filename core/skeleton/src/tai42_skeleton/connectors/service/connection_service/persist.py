"""The encrypted connection write, the slot and the account it claims, and the errors a write refuses with."""

from __future__ import annotations

from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.store import (
    ConnectionAccountTakenError,
    ConnectionSlot,
    ConnectionSlotTakenError,
    slot_of,
)

from tai42_skeleton.connectors.service import connection_service as _svc
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, sealed_connection

from .letting_go import purge_lapsed_slot_holder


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


def second_connection_text(noun: str, service: str) -> str:
    """What a new connection of a ``one`` connector answers beside its owner's private one."""
    return f"you already have a {noun} for {service}: reconnect it"


def beside_the_private_one_text(noun: str, service: str) -> str:
    """What a connection that would become its owner's private one answers beside the one they have."""
    return f"you already have a {noun} for {service}: disconnect one of them"


async def refuse_a_held_slot(slot: ConnectionSlot, refusal: str, *, claimant: str | None = None) -> None:
    """Refuse an act whose write would claim ``slot`` while a connection other than ``claimant`` holds it.

    A private slot answers ``refusal``, and a lapsed holder of it refuses nothing: the write purges
    it. The store's slot index decides at the write; this answers the person before a sign-in they
    could not complete.
    """
    holder = await _svc.token_store().slot_holder(slot)
    if holder is None or holder.connection_id == claimant:
        return
    if slot.visibility == "shared":
        raise ConnectionConflictError(str(ConnectionSlotTakenError(slot)))
    if not holder.lapsed:
        raise ConnectionConflictError(refusal)


async def _persist(record: ConnectionRecord, *, expected_blob: bytes | None = None) -> bytes:
    """Encrypt the record and write it through the token store: a new one, or over the one read.

    Answers the ciphertext written, the ``expected_blob`` of a next write over it.

    ``expected_blob`` is the ciphertext the read-modify-write loaded from; the store commits only if
    the stored blob still equals it (atomic compare-and-set). A miss means a concurrent writer
    changed the record — possibly rotating its refresh token — so overwriting would corrupt it:
    :class:`ConcurrentConnectionUpdateError`, or
    :class:`~tai42_skeleton.connectors.store.persistence.ConnectionNotFoundError` where the record is
    gone. Without it the record is created. An account another connection holds is refused with its
    ``409``; a held slot raises the store's :class:`ConnectionSlotTakenError`.
    """
    store = _svc.token_store()
    sealed = sealed_connection(record)
    try:
        committed = await store.put(sealed, create_only=expected_blob is None, expected_blob=expected_blob)
    except ConnectionAccountTakenError as exc:
        raise ConnectionConflictError(str(exc)) from exc
    if committed:
        return sealed.blob
    if await store.get(record.connection_id, include_expired=True, durable=True) is None:
        raise ConnectionNotFoundError(record.connection_id)
    raise ConcurrentConnectionUpdateError(record.connection_id)


async def persist_claiming_its_slot(
    record: ConnectionRecord, refusal: str, *, expected_blob: bytes | None = None
) -> bytes:
    """:func:`_persist` a record that claims its slot, its owner's lapsed holder of a private one purged first.

    A held private slot is refused with ``refusal``, a held shared one with the store's text. A
    record that holds no slot claims none.
    """
    if record.single and not record.shared:
        await purge_lapsed_slot_holder(slot_of(record), claimant=record.connection_id)
    try:
        return await _persist(record, expected_blob=expected_blob)
    except ConnectionSlotTakenError as exc:
        raise ConnectionConflictError(str(exc) if exc.slot.visibility == "shared" else refusal) from exc
