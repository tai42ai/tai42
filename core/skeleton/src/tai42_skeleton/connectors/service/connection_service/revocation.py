"""Revoke a connection in place: its grant at the vendor first, then the record ``revoked`` with nothing held."""

from __future__ import annotations

from typing import Any

from tai42_contract.connectors.models import ConnectionRecord, VendorRevocation

from tai42_skeleton.connectors.service import connection_service as _svc

from .disconnect import revoke_held_grant_returning_vendor_revocation
from .persist import _persist


def revoked_record(
    record: ConnectionRecord, vendor_revocation: VendorRevocation | None, **fields: Any
) -> ConnectionRecord:
    """``record`` written ``revoked`` with ``fields`` besides: tokens and values gone, ``vendor_revocation`` kept."""
    return record.rewritten(
        {
            "state": "revoked",
            "state_text": None,
            "access_token": None,
            "refresh_token": None,
            "access_token_expires_at": None,
            "config_values": {},
            "vendor_revocation": vendor_revocation,
            **fields,
        }
    )


async def revoke_connection(connection_id: str) -> VendorRevocation | None:
    """Revoke the connection ``connection_id`` under its lock and answer its ``vendor_revocation``.

    The record is read lapsed or live. Its grant is revoked at the vendor (a record holding none
    sends nothing and keeps the ``vendor_revocation`` it holds); then the record is written
    ``revoked`` in place, its tokens and values gone and the vendor's answer kept, holding the
    slot it held. A vendor that did not revoke the grant stops nothing: its answer is the record's.
    A record already ``revoked`` is revoked no further and answers the ``vendor_revocation`` it holds.
    """
    async with _svc.connection_lock(connection_id):
        record, started_blob = await _svc.load_record_with_blob(connection_id, include_expired=True)
        if record.state == "revoked":
            return record.vendor_revocation
        vendor_revocation = await revoke_held_grant_returning_vendor_revocation(record)
        await _persist(revoked_record(record, vendor_revocation), expected_blob=started_blob)
    return vendor_revocation
