"""Reads over a LINKED person's aggregated thread: the routes it spans and its newest record."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_contract.conversations import Person

    from tai42_skeleton.conversations.models import ConversationRecord
    from tai42_skeleton.conversations.records import ConversationRecordStore


def person_routes(person: Person) -> set[str]:
    """Every route name the person has written under, straight off its address rows.

    The routes whose indexes the aggregated transcript spans and the authz checks read.
    """
    return {route for address in person.addresses for route in address.routes}


async def newest_person_thread_record(
    store: ConversationRecordStore, person: Person, thread_id: str
) -> ConversationRecord | None:
    """The newest record of ``person``'s aggregated thread ``thread_id`` that is not a send record.

    A send record (``origin`` ``"send"``) marks where the deployment sent to, not where the person
    last wrote from, so it is skipped. The merged index is read newest first through
    :meth:`ConversationRecordStore.iter_thread_records`. ``None`` when none is left; each caller
    raises its own error on ``None``.
    """
    async for record in store.iter_thread_records(sorted(person_routes(person)), thread_id):
        if record.origin != "send":
            return record
    return None
