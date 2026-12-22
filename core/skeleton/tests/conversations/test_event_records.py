"""The event turn's store surface — the event dedupe family (its own key namespace running
the SAME claim as the channel door), the thread-membership check the event door takes before
entering a thread, the newest-record reader delivery reads a thread's identity from, and the
round-trip of an event record's ``inbound_kind`` / ``inbound_event`` / ``submitted_by``
fields against the faked redis hash + string + Lua seam."""

from __future__ import annotations

import time

import pytest

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore

from .conftest import create_record, store_on_fake_redis
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures("redis_conversations_backend")


def _event_record(message_id: str = "e1", *, thread_id: str = "bridge:line:t1", **over) -> ConversationRecord:
    """A delivered event record — the shape an event turn persists once it has answered."""
    now = time.time()
    fields = {
        "message_id": message_id,
        "route_name": "line",
        "door": "channel:twilio",
        "thread_id": thread_id,
        "client_address": "+15550002222",
        "our_identity": "+15550001111",
        "origin": "client",
        "inbound_kind": "event",
        "inbound_text": "",
        "inbound_event": {"event_id": "E1", "kind": "provider.update", "payload": {"n": 1}},
        "submitted_by": "svc-1",
        "answer_status": "answered",
        "answer": "handled",
        "delivery_status": DeliveryStatus.PENDING_DELIVERY,
        "created_at": now,
        "updated_at": now,
    }
    fields.update(over)
    return ConversationRecord(**fields)  # type: ignore[arg-type]


# -- the event dedupe family --------------------------------------------------


async def test_claim_event_is_idempotent(monkeypatch):
    store = store_on_fake_redis(monkeypatch, FakeRecordRedis(), ConversationRecordStore)
    first = await store.claim_event("line", "E1", "e-a")
    assert first == "e-a"  # fresh claim keeps the caller's id
    # A redelivered event of the same (route, event_id) returns the FIRST id — no second turn.
    again = await store.claim_event("line", "E1", "e-b")
    assert again == "e-a"
    # A different event id on the same route is independent.
    other = await store.claim_event("line", "E2", "e-c")
    assert other == "e-c"


async def test_get_event_owner_reads_without_claiming(monkeypatch):
    store = store_on_fake_redis(monkeypatch, FakeRecordRedis(), ConversationRecordStore)
    assert await store.get_event_owner("line", "E1") is None
    assert await store.claim_event("line", "E1", "e-a") == "e-a"
    assert await store.get_event_owner("line", "E1") == "e-a"


async def test_event_family_never_collides_with_a_channel_dedupe(monkeypatch):
    store = store_on_fake_redis(monkeypatch, FakeRecordRedis(), ConversationRecordStore)
    # The same id string reached through both doors keys two distinct markers.
    assert await store.claim_inbound("event", "dup", "chan-owner") == "chan-owner"
    assert await store.claim_event("event", "dup", "event-owner") == "event-owner"
    assert await store.get_inbound_owner("event", "dup") == "chan-owner"
    assert await store.get_event_owner("event", "dup") == "event-owner"


# -- thread membership --------------------------------------------------------


async def test_thread_exists_is_true_only_for_a_created_thread_of_the_route(monkeypatch):
    fake = FakeRecordRedis()
    fake.seed_route("line")
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    await create_record(store, _event_record("e1", thread_id="bridge:line:t1"))
    assert await store.thread_exists("line", "bridge:line:t1") is True
    # A thread the route never created, and the same id on another route, are both absent.
    assert await store.thread_exists("line", "bridge:line:unknown") is False
    assert await store.thread_exists("other", "bridge:line:t1") is False


# -- the newest-record reader -------------------------------------------------


async def test_latest_thread_record_returns_the_newest_record(monkeypatch):
    fake = FakeRecordRedis()
    fake.seed_route("line")
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    base = time.time()
    await create_record(store, _event_record("older", thread_id="bridge:line:t1", created_at=base))
    await create_record(store, _event_record("newer", thread_id="bridge:line:t1", created_at=base + 5))
    latest = await store.latest_thread_record("line", "bridge:line:t1", skip_sends=False)
    assert latest is not None
    assert latest.message_id == "newer"
    # A thread with no record reads as ``None``, never a silent empty record.
    assert await store.latest_thread_record("line", "bridge:line:absent", skip_sends=False) is None


async def test_latest_thread_record_reads_past_a_member_removed_during_its_walk(monkeypatch):
    fake = FakeRecordRedis()
    fake.seed_route("line")
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    monkeypatch.setattr(store, "settings", store.settings.model_copy(update={"thread_queue_depth": 2}))
    base = time.time()
    await create_record(store, _event_record("older", thread_id="bridge:line:t1", created_at=base))
    await create_record(store, _event_record("newer", thread_id="bridge:line:t1", created_at=base + 1))
    for offset, message_id in ((2, "send-a"), (3, "send-b")):
        await create_record(
            store,
            _event_record(
                message_id,
                thread_id="bridge:line:t1",
                created_at=base + offset,
                origin="send",
                sent_by="notify",
                inbound_kind="message",
                inbound_event=None,
                submitted_by=None,
            ),
        )
    thread_key = store.settings.keyspace.thread_index_key("line", "bridge:line:t1")
    load = type(store)._load_searched_record
    calls = 0

    async def _load_then_remove_newest(self, r, message_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            await r.zrem(thread_key, "send-b")
        return await load(self, r, message_id)

    monkeypatch.setattr(type(store), "_load_searched_record", _load_then_remove_newest)

    latest = await store.latest_thread_record("line", "bridge:line:t1", skip_sends=True)

    assert latest is not None
    assert latest.message_id == "newer"


# -- record round-trip of the event fields ------------------------------------


async def test_event_record_round_trips_the_new_fields(monkeypatch):
    fake = FakeRecordRedis()
    fake.seed_route("line")
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    await create_record(store, _event_record("e1"))
    loaded = await store.get_record("e1")
    assert loaded is not None
    assert loaded.inbound_kind == "event"
    assert loaded.inbound_event == {"event_id": "E1", "kind": "provider.update", "payload": {"n": 1}}
    assert loaded.submitted_by == "svc-1"
    assert loaded.inbound_text == ""


async def test_message_record_carries_the_field_defaults(monkeypatch):
    fake = FakeRecordRedis()
    fake.seed_route("line")
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    now = time.time()
    record = ConversationRecord(
        message_id="m1",
        route_name="line",
        door="channel:twilio",
        thread_id="bridge:line:t1",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="ask",
        answer_status="answered",
        answer="hi",
        created_at=now,
        updated_at=now,
    )
    assert record.inbound_kind == "message"
    assert record.inbound_event is None
    assert record.submitted_by is None
    await create_record(store, record)
    loaded = await store.get_record("m1")
    assert loaded is not None
    assert loaded.inbound_kind == "message"
    assert loaded.inbound_event is None
    assert loaded.submitted_by is None
