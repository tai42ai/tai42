"""The pending-message seam: the participant messages accepted after a given one on its thread.

A body running inside a conversation turn asks this — through ``tai42_app.conversations`` — to
learn whether a newer message is waiting, so it can yield before an irreversible step. It reads
the same thread index the turn engine batches over (``accepted_after``), so the seam and the
batch gather share ONE read of what is pending. A pairing message is a turn of its own, so no turn
gives way to one.
"""

from __future__ import annotations

from tai42_contract.app import PendingMessage

from tai42_skeleton.conversations import cache


async def pending_messages(*, after: str) -> list[PendingMessage]:
    """The ``accepted`` participant messages accepted after ``after`` on its own thread, in acceptance order.

    ``after`` is a message_id — the asking turn's own lead. Its record fixes the route, the
    thread and the acceptance moment to read past; a strictly-later ``accepted`` participant
    ``message`` record on that thread, no pairing message, becomes a :class:`PendingMessage` carrying
    its ``inbound_text`` and its thread-index score (the epoch seconds it was accepted at). An ``after``
    that names no record reads as an empty list.
    """
    store = cache.get_conversations_manager().records
    after_record = await store.get_record(after)
    if after_record is None:
        return []
    records = await store.accepted_after(after_record.route_name, after_record.thread_id, after_record.created_at)
    return [
        PendingMessage(message_id=record.message_id, text=record.inbound_text, accepted_at=record.created_at)
        for record in records
        if not record.pairing
    ]
