"""The threads the thread and person delete tests forget, and the delivered records they seed there."""

from __future__ import annotations

import time

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import create_record

THREAD = "bridge:chat:+15550001111"
PERSON_THREAD = "bridge:@person:p1"


async def seed_delivered_record(*, message_id: str, route_name: str, thread_id: str) -> None:
    """One delivered record under ``route_name`` on ``thread_id`` — a distinct message id per
    call, so a thread spanning several routes gets a distinct record on each."""
    now = time.time()
    await create_record(
        ConversationRecordStore(ConversationsSettings()),
        ConversationRecord(
            message_id=message_id,
            route_name=route_name,
            door="channel:twilio",
            thread_id=thread_id,
            client_address="+15550001111",
            our_identity="+15550001111",
            origin="client",
            inbound_text="ask",
            answer_status="answered",
            answer="the answer",
            delivery_status=DeliveryStatus.DELIVERED,
            created_at=now,
            updated_at=now,
        ),
    )
