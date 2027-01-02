"""Replace the deployment's shared connection of a ``one`` connector: the record a share's claim of its slot meets."""

from __future__ import annotations

from datetime import UTC, datetime

from tai42_contract.connectors.store import ConnectionSlotTakenError, slot_of

from tai42_skeleton.access_control.management import principal_display_name
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.redis_pg import token_store

from .letting_go import purge_lapsed_slot_holder
from .persist import _persist
from .revocation import let_go_for_the_record, revoked_record


async def replace_shared_connection(holder_id: str, *, sharer: str, noun: str) -> bool:
    """Write ``holder_id``, the holder of its connector's shared slot, its owner's private one, revoked, under its lock.

    The connection is read lapsed or live, and ``sharer``'s display name before the vendor is
    called, so a name that cannot be read leaves the record as it is and nothing revoked. Its
    credential is let go of, then it is written ``private`` and ``revoked`` with the reason naming
    that name, the connector's ``noun`` and the write's UTC date, its secrets gone, the vendor's
    answer its ``vendor_revocation``. The write resets its session, so a lapsed record is listed to
    its owner again. It takes its owner's private slot where that is free or a lapsed record of
    theirs holds it (purged), and stands beside the live private one its owner holds, holding no
    slot, where one does.
    A record that no longer holds the slot under the lock is left as it is, another write having moved
    it: ``False`` is answered.
    """
    async with connection_lock(holder_id):
        holder = await token_store().get(holder_id, include_expired=True, durable=True)
        if holder is None or not (holder.facts.shared and holder.facts.single):
            return False
        sharer_name = await principal_display_name(sharer)
        replaced = revoked_record(
            holder.facts,
            await let_go_for_the_record(holder),
            visibility="private",
            shared_with=None,
            state_text=f"replaced by {sharer_name}'s shared {noun} on {datetime.now(UTC).date().isoformat()}",
        )
        await purge_lapsed_slot_holder(slot_of(replaced), claimant=holder_id)
        try:
            await _persist(replaced, expected_blob=holder.blob)
        except ConnectionSlotTakenError:
            await _persist(replaced.rewritten({"single": False}), expected_blob=holder.blob)
    return True
