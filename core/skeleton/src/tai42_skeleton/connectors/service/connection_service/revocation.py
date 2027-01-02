"""Revoke a connection in place — let go of its credential, then the record ``revoked`` — and remove a revoked one."""

from __future__ import annotations

from typing import Any

from tai42_contract.connectors.models import ConnectionFacts, ConnectionRecord, VendorRevocation
from tai42_contract.connectors.store import StoredConnection

from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_connection
from tai42_skeleton.connectors.store.redis_pg import token_store

from .letting_go import let_go, vendor_revocation_of
from .persist import _persist


def revoked_record(
    facts: ConnectionFacts, vendor_revocation: VendorRevocation | None, **fields: Any
) -> ConnectionRecord:
    """The connection of ``facts`` as ``revoked``, holding no secret, with ``fields`` besides."""
    revoked = facts.rewritten(
        {
            "state": "revoked",
            "state_text": None,
            "access_token_expires_at": None,
            "vendor_revocation": vendor_revocation,
            **fields,
        }
    )
    return ConnectionRecord.opened(revoked, None)


async def let_go_for_the_record(connection: StoredConnection) -> VendorRevocation | None:
    """Let go of ``connection`` and answer the ``vendor_revocation`` it keeps; the one it has where nothing was sent."""
    outcome = await let_go(connection)
    return connection.facts.vendor_revocation if outcome is None else vendor_revocation_of(outcome)


async def revoke_connection(connection_id: str) -> VendorRevocation | None:
    """Revoke the connection ``connection_id`` under its lock and answer its ``vendor_revocation``.

    The connection is read lapsed or live. Its credential is let go of
    (:func:`~tai42_skeleton.connectors.service.connection_service.letting_go.let_go`); then the
    record is written ``revoked`` in place, its secrets gone and the vendor's answer kept, holding
    the slot it held. A vendor that did not revoke stops nothing: its answer is the record's.
    A record already ``revoked`` is revoked no further and answers the ``vendor_revocation`` it holds.
    """
    async with connection_lock(connection_id):
        connection = await load_connection(connection_id, include_expired=True, durable=True)
        if connection.facts.state == "revoked":
            return connection.facts.vendor_revocation
        vendor_revocation = await let_go_for_the_record(connection)
        await _persist(revoked_record(connection.facts, vendor_revocation), expected_blob=connection.blob)
    return vendor_revocation


async def remove_revoked_connection(connection_id: str) -> bool:
    """Remove the ``revoked`` connection ``connection_id`` under its lock; ``False`` where it is already gone.

    A connection not ``revoked`` is refused with ``ValueError``: its credential is let go of first.
    """
    async with connection_lock(connection_id):
        try:
            connection = await load_connection(connection_id, include_expired=True, durable=True)
        except ConnectionNotFoundError:
            return False
        if connection.facts.state != "revoked":
            raise ValueError(f"connection {connection_id} is not revoked; its grant is revoked before its removal")
        await token_store().delete(connection_id)
    return True
