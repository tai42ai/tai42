"""Erasing a linked person ENTIRELY — the ``delete_conversation_person`` op and the store
``erase`` beneath it.

The proof is that every person-scoped store is gone after the door runs: the aggregated
``bridge:@person:{id}`` thread (checkpoint, records, indexes), the person row, and every
address→person index mapping. The door is idempotent (a second run is not a 404), refuses a
turn in flight (409), and is a loud 501 when the checkpoint provider cannot forget a thread.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest
from langgraph.checkpoint.base import BaseCheckpointSaver
from tai42_contract.conversations import ChannelConversationRoute, Person, PersonAddress
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.caps import ThreadBusyError
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.persons import ConversationPersonStore, _address_key_of
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotSupportedError
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.utils import redis_lease as redis_lease_module

from .conftest import answer_checkpoints_with, create_record
from .fake_record_redis import FakeRecordRedis
from .quoting_records import QUOTED_TEXT, holds_text, quoting_records
from .read_doors_harness import RoutingRowsManager

_PERSON_ID = "p1"
_PERSON_THREAD = "bridge:@person:p1"


def _person() -> Person:
    return Person(
        person_id=_PERSON_ID,
        target_kind="agent",
        target_name="relay",
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=["chat-a"],
                our_identity="+1",
                address="+1000",
                linked_at=datetime.now(UTC),
            ),
            PersonAddress(
                door="channel:whatsapp",
                routes=["chat-b"],
                our_identity="+2",
                address="+2000",
                linked_at=datetime.now(UTC),
            ),
        ],
    )


@pytest.fixture
def fake(monkeypatch) -> FakeRecordRedis:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    ctx = client_ctx_yielding(fake)
    monkeypatch.setattr(records_module, "client_ctx", ctx)
    monkeypatch.setattr(persons_module, "client_ctx", ctx)
    monkeypatch.setattr(redis_lease_module, "client_ctx", ctx)
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: RoutingRowsManager())
    return fake


def _seed_person(fake: FakeRecordRedis, person: Person) -> None:
    settings = ConversationsSettings()
    fake._strings[settings.keyspace.person_key(person.person_id)] = person.model_dump_json()
    for address in person.addresses:
        index_key = settings.keyspace.person_index_key(person.target_kind, person.target_name)
        fake._hashes.setdefault(index_key, {})[_address_key_of(address)] = person.person_id


async def _seed_record(route_name: str, message_id: str) -> None:
    now = time.time()
    await create_record(
        ConversationRecordStore(ConversationsSettings()),
        ConversationRecord(
            message_id=message_id,
            route_name=route_name,
            door="channel:twilio",
            thread_id=_PERSON_THREAD,
            client_address="+1000",
            our_identity="+1000",
            origin="client",
            inbound_text="ask",
            answer_status="answered",
            answer="the answer",
            delivery_status=DeliveryStatus.DELIVERED,
            created_at=now,
            updated_at=now,
        ),
    )


async def _seed_accepted(route_name: str, message_id: str) -> None:
    now = time.time()
    await create_record(
        ConversationRecordStore(ConversationsSettings()),
        ConversationRecord(
            message_id=message_id,
            route_name=route_name,
            door="channel:twilio",
            thread_id=_PERSON_THREAD,
            client_address="+1000",
            our_identity="+1000",
            origin="client",
            inbound_text="ask",
            delivery_status=DeliveryStatus.ACCEPTED,
            created_at=now,
            updated_at=now,
        ),
        intake_token="tok",
    )


# -- store erase -------------------------------------------------------------


async def test_store_erase_removes_the_row_and_its_index_mappings(fake):
    person = _person()
    _seed_person(fake, person)
    settings = ConversationsSettings()

    row_removed, fields_removed = await ConversationPersonStore(settings).erase(person, [], [])

    assert row_removed is True
    assert fields_removed == 2
    assert settings.keyspace.person_key(_PERSON_ID) not in fake._strings
    assert fake._hashes.get(settings.keyspace.person_index_key("agent", "relay"), {}) == {}


async def test_store_erase_is_idempotent(fake):
    person = _person()
    _seed_person(fake, person)
    store = ConversationPersonStore(ConversationsSettings())
    await store.erase(person, [], [])

    row_removed, fields_removed = await store.erase(person, [], [])

    assert row_removed is False
    assert fields_removed == 0


# -- the op ------------------------------------------------------------------


async def test_delete_person_erases_every_person_scoped_store(fake, checkpoint_saver):
    person = _person()
    _seed_person(fake, person)
    fake.seed_route("chat-a")
    fake.seed_route("chat-b")
    await _seed_record("chat-a", "pa")
    await _seed_record("chat-b", "pb")
    settings = ConversationsSettings()
    # A mode override on the aggregated thread, so its teardown by ``drop_thread`` is asserted.
    fake._strings[settings.keyspace.mode_key(_PERSON_THREAD)] = "manual"

    result = await ops.delete_conversation_person(_PERSON_ID)

    assert result == {
        "person_id": _PERSON_ID,
        "removed": 2,
        "erased": True,
        "states_erased": 0,
        "absorbed_person_ids": [],
    }
    # a. the aggregated agent checkpoint — forgotten once.
    assert checkpoint_saver.deleted == [_PERSON_THREAD]
    # b. the answer records + both route indexes + the thread's mode override.
    assert settings.keyspace.record_key("pa") not in fake._hashes
    assert settings.keyspace.record_key("pb") not in fake._hashes
    assert settings.keyspace.mode_key(_PERSON_THREAD) not in fake._strings
    for route_name in ("chat-a", "chat-b"):
        assert settings.keyspace.thread_index_key(route_name, _PERSON_THREAD) not in fake._zsets
        assert _PERSON_THREAD not in fake._zsets.get(settings.keyspace.route_threads_key(route_name), {})
    # c. the person row.
    assert settings.keyspace.person_key(_PERSON_ID) not in fake._strings
    # d. every address→person index mapping.
    assert fake._hashes.get(settings.keyspace.person_index_key("agent", "relay"), {}) == {}


async def test_delete_person_leaves_no_store_holding_a_quoted_text(fake, checkpoint_saver):
    person = _person()
    _seed_person(fake, person)
    fake.seed_route("chat-a")
    store = ConversationRecordStore(ConversationsSettings())
    for record in quoting_records("chat-a", _PERSON_THREAD, "+1000", "+1000"):
        await create_record(store, record)
    assert holds_text(fake, QUOTED_TEXT)

    await ops.delete_conversation_person(_PERSON_ID)

    assert not holds_text(fake, QUOTED_TEXT)


async def test_delete_person_is_idempotent(fake, checkpoint_saver):
    person = _person()
    _seed_person(fake, person)
    fake.seed_route("chat-a")
    fake.seed_route("chat-b")
    await _seed_record("chat-a", "pa")

    first = await ops.delete_conversation_person(_PERSON_ID)
    assert first["erased"] is True

    # The row is gone; a retry is not a 404 — the checkpoint is forgotten again and erased is
    # False, so a partial run is finished rather than surfacing an error.
    second = await ops.delete_conversation_person(_PERSON_ID)
    assert second == {
        "person_id": _PERSON_ID,
        "removed": 0,
        "erased": False,
        "states_erased": 0,
        "absorbed_person_ids": [],
    }
    assert checkpoint_saver.deleted == [_PERSON_THREAD, _PERSON_THREAD]


def _route(**over: str) -> ChannelConversationRoute:
    """``chat-a``, its target the model call, as ``svc`` owns it."""
    fields = {
        "owner": "svc",
        "route_name": "chat-a",
        "door": "channel:twilio",
        "target_kind": "tool",
        "target_name": "model_call",
        "runs_as": "svc",
        "our_identity": "+1",
        "runs_as_fingerprint": "fp",
    }
    return ChannelConversationRoute.model_validate(fields | over)


@pytest.mark.parametrize(
    "routes",
    [
        pytest.param((_route(),), id="the route as it was"),
        pytest.param((), id="the route gone"),
        pytest.param((_route(target_kind="agent", target_name="helper"),), id="the route re-pointed at an agent"),
        pytest.param((_route(owner="other", runs_as="other"),), id="the route recreated under another owner"),
    ],
)
async def test_an_erase_forgets_the_persons_model_call_thread_once_and_its_retry_finds_none_left(
    fake, checkpoint_saver, monkeypatch, routes
):
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: RoutingRowsManager(*routes))
    _seed_person(fake, _person())
    fake.seed_route("chat-a")
    await _seed_record("chat-a", "pa")
    model_call_thread = stored_thread_name("svc", _PERSON_THREAD)
    store = ConversationRecordStore(ConversationsSettings())
    await store.add_thread_memory(_PERSON_THREAD, "memory", model_call_thread)

    first = await ops.delete_conversation_person(_PERSON_ID)
    assert first["erased"] is True
    assert checkpoint_saver.deleted == [_PERSON_THREAD, model_call_thread]
    assert await store.thread_memories(_PERSON_THREAD) == []

    # The row is gone with the thread's record of its memories: no write can name the person again, so the retry
    # forgets the aggregated checkpoint alone.
    second = await ops.delete_conversation_person(_PERSON_ID)
    assert second["erased"] is False
    assert checkpoint_saver.deleted == [_PERSON_THREAD, model_call_thread, _PERSON_THREAD]


async def test_delete_unknown_person_forgets_the_checkpoint_with_erased_false(fake, checkpoint_saver):
    result = await ops.delete_conversation_person("never-seen")

    assert result == {
        "person_id": "never-seen",
        "removed": 0,
        "erased": False,
        "states_erased": 0,
        "absorbed_person_ids": [],
    }
    assert checkpoint_saver.deleted == ["bridge:@person:never-seen"]


async def test_an_erase_of_a_person_whose_row_is_gone_forgets_the_memories_still_recorded(fake, checkpoint_saver):
    store = ConversationRecordStore(ConversationsSettings())
    await store.add_thread_memory(_PERSON_THREAD, "memory", stored_thread_name("svc", _PERSON_THREAD))

    result = await ops.delete_conversation_person(_PERSON_ID)

    assert result["erased"] is False
    assert checkpoint_saver.deleted == [_PERSON_THREAD, stored_thread_name("svc", _PERSON_THREAD)]


async def test_delete_person_with_a_turn_in_flight_is_a_409(fake, checkpoint_saver):
    person = _person()
    _seed_person(fake, person)
    fake.seed_route("chat-a")
    fake.seed_route("chat-b")
    await _seed_accepted("chat-a", "live")
    settings = ConversationsSettings()

    with pytest.raises(ConflictError, match="turn in flight"):
        await ops.delete_conversation_person(_PERSON_ID)
    # Refused before any teardown: the checkpoint, the record and the person row all stand.
    assert checkpoint_saver.deleted == []
    assert settings.keyspace.record_key("live") in fake._hashes
    assert settings.keyspace.person_key(_PERSON_ID) in fake._strings


async def test_delete_person_linked_refuses_503_when_a_foreign_worker_holds_the_lease(
    fake, checkpoint_saver, monkeypatch
):
    # The LINKED branch: a sibling worker holds the aggregated thread's cross-worker lease. As a
    # live-caller sync door the erase bounds its acquisition and refuses with the loud, retriable
    # ThreadBusyError (a 503) rather than blocking past the proxy timeout; nothing is torn down.
    monkeypatch.setenv("CONVERSATIONS_SYNC_DOOR_WAIT_SECONDS", "0.1")
    caps_module._CAPS_CACHE.clear()
    person = _person()
    _seed_person(fake, person)
    fake.seed_route("chat-a")
    fake.seed_route("chat-b")
    settings = ConversationsSettings()
    key = settings.keyspace.thread_lease_key(_PERSON_THREAD)
    await fake.set(key, "foreign-token", px=120_000, nx=True)

    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        await ops.delete_conversation_person(_PERSON_ID)

    assert checkpoint_saver.deleted == []
    assert settings.keyspace.person_key(_PERSON_ID) in fake._strings
    assert fake._strings.get(key) == "foreign-token"


async def test_delete_person_gone_branch_refuses_503_when_a_foreign_worker_holds_the_lease(
    fake, checkpoint_saver, monkeypatch
):
    # The ALREADY-GONE branch (no person row) takes the same bounded acquisition on the
    # aggregated thread, so a foreign worker's lease refuses it with a clean 503 before the
    # checkpoint delete.
    monkeypatch.setenv("CONVERSATIONS_SYNC_DOOR_WAIT_SECONDS", "0.1")
    caps_module._CAPS_CACHE.clear()
    settings = ConversationsSettings()
    key = settings.keyspace.thread_lease_key("bridge:@person:never-seen")
    await fake.set(key, "foreign-token", px=120_000, nx=True)

    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        await ops.delete_conversation_person("never-seen")

    assert checkpoint_saver.deleted == []
    assert fake._strings.get(key) == "foreign-token"


async def test_delete_person_blank_id_is_a_400(fake):
    with pytest.raises(BadRequestError, match="non-blank person identifier"):
        await ops.delete_conversation_person("   ")


async def test_delete_person_is_a_loud_501_without_a_checkpoint_deleter(fake, monkeypatch):
    person = _person()
    _seed_person(fake, person)
    fake.seed_route("chat-a")

    class _BaseDeleteSaver(BaseCheckpointSaver):
        """Keeps the base's ``adelete_thread``, which raises ``NotImplementedError``."""

    answer_checkpoints_with(monkeypatch, _BaseDeleteSaver())

    with pytest.raises(NotSupportedError) as raised:
        await ops.delete_conversation_person(_PERSON_ID)
    assert str(raised.value) == (
        "checkpoint provider 'memory' exposes no adelete_thread, so a conversation thread's memory "
        "cannot be forgotten on it"
    )


async def test_delete_person_501_without_a_backend(monkeypatch):
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager

    monkeypatch.setattr(ops, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings()))
    with pytest.raises(NotSupportedError):
        await ops.delete_conversation_person(_PERSON_ID)
