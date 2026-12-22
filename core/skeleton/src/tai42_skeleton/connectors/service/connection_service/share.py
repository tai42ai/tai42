"""Write a connection's sharing: the deployment's shared one of its connector, or private again."""

from __future__ import annotations

from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.store import ConnectionSlotTakenError

from tai42_skeleton.connectors.service import connection_service as _svc

from .persist import _persist, slot_of
from .replacement import replace_shared_connection
from .validation import installed_connector


async def write_sharing(shared: ConnectionRecord) -> None:
    """Store ``shared``'s ``visibility`` and ``shared_with`` on its stored record, under the connection lock.

    Only the sharing fields move, and the slot with them. A record whose sharing already is
    ``shared``'s is answered unchanged: nothing is written. Any other change of a connection whose
    connector no installed item ships is refused (``ValueError``, a 400). A share of a ``one`` connector's
    connection where the deployment shares another replaces that one first, lapsed or live
    (:func:`replace_shared_connection`); a share that loses the shared slot to another share
    meanwhile replaces that one in turn.
    """
    async with _svc.connection_lock(shared.connection_id):
        record, started_blob = await _svc.load_record_with_blob(shared.connection_id)
        if (record.visibility, record.shared_with) == (shared.visibility, shared.shared_with):
            return
        installed_connector(record.connector_id)
        updated = record.rewritten({"visibility": shared.visibility, "shared_with": shared.shared_with})
        slot = slot_of(updated)
        while True:
            if slot.single and slot.visibility == "shared":
                holder = await _svc.token_store().slot_holder(slot)
                if holder is not None:
                    await replace_shared_connection(slot, holder.connection_id, sharer=updated.owner)
            try:
                await _persist(updated, expected_blob=started_blob, slot=slot)
            except ConnectionSlotTakenError:
                continue
            return
