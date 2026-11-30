"""Write a connection's sharing: the deployment's shared one of its connector, or private again."""

from __future__ import annotations

from tai42_contract.connectors.models import ConnectionRecord

from tai42_skeleton.connectors.service import connection_service as _svc

from .persist import _persist, slot_of


async def write_sharing(shared: ConnectionRecord) -> None:
    """Store ``shared``'s ``visibility`` and ``shared_with`` on its stored record, under the connection lock.

    Only the sharing fields move; the slot moves with them, so a ``one`` connector's second shared
    connection is refused with its ``409``.
    """
    async with _svc.connection_lock(shared.connection_id):
        record, started_blob = await _svc.load_record_with_blob(shared.connection_id)
        updated = record.rewritten({"visibility": shared.visibility, "shared_with": shared.shared_with})
        await _persist(updated, expected_blob=started_blob, slot=slot_of(updated))
