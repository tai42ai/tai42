"""The pending-message seam: the thread read a body running inside a turn asks to learn a newer message is waiting."""

from __future__ import annotations

import time

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.pending import pending_messages
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import create_record
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures("redis_conversations_backend")

_THREAD = "bridge:line:t"


@pytest.fixture
def store(monkeypatch) -> ConversationRecordStore:
    fake = FakeRecordRedis()
    fake.seed_route("line")
    monkeypatch.setattr(records_module, "client_ctx", client_ctx_yielding(fake))
    return ConversationRecordStore(ConversationsSettings())


def _accepted(message_id: str, created_at: float, text: str, *, thread_id: str = _THREAD) -> ConversationRecord:
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id=thread_id,
        client_address="+15550002222",
        our_identity="+15550001111",
        provider_message_id=f"PID-{message_id}",
        origin="client",
        inbound_text=text,
        delivery_status=DeliveryStatus.ACCEPTED,
        created_at=created_at,
        updated_at=created_at,
    )


async def test_pending_messages_projects_the_later_accepted_messages(store):
    now = time.time()
    await create_record(store, _accepted("lead", now, "first"), intake_token="w")
    await create_record(store, _accepted("f1", now + 1, "second"), intake_token="w")
    await create_record(store, _accepted("f2", now + 2, "third"), intake_token="w")

    pending = await pending_messages(after="lead")
    assert [(m.message_id, m.text, m.accepted_at) for m in pending] == [
        ("f1", "second", now + 1),
        ("f2", "third", now + 2),
    ]


async def test_a_newer_message_on_another_thread_of_the_route_is_not_pending(store):
    now = time.time()
    await create_record(store, _accepted("lead", now, "first"), intake_token="w")
    await create_record(store, _accepted("other", now + 1, "second", thread_id="bridge:line:u"), intake_token="w")
    await create_record(store, _accepted("newer", now + 2, "third"), intake_token="w")

    assert [m.message_id for m in await pending_messages(after="lead")] == ["newer"]


async def test_pending_messages_of_an_unknown_after_is_empty(store):
    now = time.time()
    await create_record(store, _accepted("lead", now, "first"), intake_token="w")
    # An ``after`` that names no record — an unknown lead — reads as nothing pending.
    assert await pending_messages(after="ghost") == []


async def test_the_facet_forwards_pending_messages_to_the_app():
    from tai42_skeleton.app.conversations_facet import ConversationsFacet

    class _App:
        def __init__(self) -> None:
            self.seen: str | None = None

        async def _conversation_pending_messages(self, *, after: str):
            self.seen = after
            return []

    app = _App()
    facet = ConversationsFacet(app)  # pyright: ignore[reportArgumentType]
    assert await facet.pending_messages(after="lead") == []
    assert app.seen == "lead"


async def test_a_pairing_message_is_pending_to_no_turn(store):
    now = time.time()
    await create_record(store, _accepted("lead", now, "first"), intake_token="w")
    pairing = _accepted("p1", now + 1, "/link").model_copy(update={"multichannel": True, "pairing": True})
    await create_record(store, pairing, intake_token="w")
    await create_record(store, _accepted("f2", now + 2, "third"), intake_token="w")

    assert [m.message_id for m in await pending_messages(after="lead")] == ["f2"]
