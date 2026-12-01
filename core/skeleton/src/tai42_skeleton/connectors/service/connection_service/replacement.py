"""Replace the deployment's shared connection of a ``one`` connector: the record a share's claim of its slot meets."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_contract.connectors.store import ConnectionSlot

from tai42_skeleton.access_control.management import principal_display_name
from tai42_skeleton.connectors.service import connection_service as _svc

from .disconnect import revoke_held_grant_returning_vendor_revocation
from .persist import _persist, slot_of


async def replace_shared_connection(slot: ConnectionSlot, holder_id: str, *, sharer: str) -> None:
    """Write ``holder_id``, the holder of the shared ``slot``, its owner's private one, revoked, under its lock.

    The record is read lapsed or live, and ``sharer``'s display name before the vendor is called, so
    a name that cannot be read leaves the record as it is and nothing revoked. Its grant is revoked
    at the vendor (a record holding none sends nothing and keeps its ``vendor_revocation``), then it
    is written ``private`` and ``revoked`` with the reason naming that name and the write's UTC date,
    its tokens and values gone, the vendor's answer its ``vendor_revocation``. The write resets its
    session, so a lapsed record is listed to its owner again. It takes its owner's private slot where
    that is free or a lapsed record of theirs holds it (purged by the claim), and stands beside the
    live private one its owner holds, holding no slot, where one does.
    A record that no longer holds the slot under the lock is left as it is: another write moved it.
    """
    async with _svc.connection_lock(holder_id):
        current = await _svc.token_store().slot_holder(slot)
        if current is None or current.connection_id != holder_id:
            return
        holder, started_blob = await _svc.load_record_with_blob(holder_id, include_expired=True)
        if not holder.shared:
            raise ConnectorError(
                f"connection {holder_id} holds the shared slot of {slot.connector_id} but its sealed record is private"
            )
        sharer_name = await principal_display_name(sharer)
        vendor_revocation = await revoke_held_grant_returning_vendor_revocation(holder)
        replaced = holder.rewritten(
            {
                "visibility": "private",
                "shared_with": None,
                "state": "revoked",
                "state_text": (
                    f"replaced by {sharer_name}'s shared connection on {datetime.now(UTC).date().isoformat()}"
                ),
                "access_token": None,
                "refresh_token": None,
                "access_token_expires_at": None,
                "config_values": {},
                "vendor_revocation": vendor_revocation,
            }
        )
        await _write_replaced(replaced, started_blob)


async def _write_replaced(replaced: ConnectionRecord, started_blob: bytes) -> None:
    """Write ``replaced`` claiming its owner's private slot; where a live record holds it, beside it with no slot."""
    slot = slot_of(replaced)
    try:
        await _persist(replaced, expected_blob=started_blob, slot=slot)
    except ConnectionConflictError:
        await _persist(replaced, expected_blob=started_blob, slot=dataclasses.replace(slot, single=False))
