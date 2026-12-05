"""Event intake records on ``tool-line`` and the stranding of one at intake by a dead worker."""

from __future__ import annotations

import time

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import create_record
from .fake_record_redis import FakeRecordRedis


def accepted_event_record(message_id: str, event_id: str = "evt-1") -> ConversationRecord:
    """An accepted ``provider.update`` event record on ``tool-line``."""
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="tool-line",
        door="channel:twilio",
        thread_id="bridge:tool-line:+15550002222",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="",
        inbound_kind="event",
        inbound_event={"event_id": event_id, "kind": "provider.update", "payload": {}},
        submitted_by="svc-int",
        delivery_status=DeliveryStatus.ACCEPTED,
        created_at=now,
        updated_at=now,
    )


async def strand_event_record(
    store: ConversationRecordStore, fake: FakeRecordRedis, record: ConversationRecord
) -> None:
    """Create ``record`` under a dead worker's intake lease that has already lapsed."""
    await create_record(store, record, intake_token="dead-worker")
    key = ConversationsSettings().keyspace.record_key(record.message_id)
    fields = await fake.hgetall(key)
    fake.seed_hash(key, fields | {"intake_claim": f"dead-worker:{time.time() - 1}"})
