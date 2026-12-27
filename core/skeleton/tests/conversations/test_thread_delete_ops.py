"""The conversation thread and person delete operations: the absolute, idempotent teardown of
a thread's checkpoint, answer records and indexes (route-keyed and linked-person aggregate),
the in-flight-turn guard, the interrupted-retry finish, and the parked-ask cascade."""

from __future__ import annotations

import time

import pytest
from pydantic import ValidationError
from tai42_contract.conversations import ApiConversationRoute
from tai42_contract.presets import PresetBody
from tai42_contract.sessions import SessionRecord
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn.model_call import record_turn_memory
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import thread_sessions as thread_sessions_module
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.response_models.conversations import PersonDeleteResult, ThreadDeleteResult

from .._fakes.session_target_owner import sessions_owned_by
from .conftest import (
    _assert_park_cancelled,
    _seed_park,
    create_record,
    hold_thread_turn,
    standing_person,
)
from .quoting_records import QUOTED_TEXT, holds_text, quoting_records
from .thread_delete_harness import PERSON_THREAD, THREAD, seed_delivered_record


async def _seed_accepted(*, message_id: str, route_name: str, thread_id: str) -> None:
    """One ``accepted`` intake record holding a live intake lease — a turn in flight."""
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
            delivery_status=DeliveryStatus.ACCEPTED,
            created_at=now,
            updated_at=now,
        ),
        intake_token="tok",
    )


async def test_delete_thread_clears_checkpoint_records_and_indexes(wired, record_redis, checkpoint_saver):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    settings = ConversationsSettings()
    assert settings.keyspace.thread_index_key("chat", THREAD) in record_redis._zsets

    result = await ops.delete_conversation_thread("chat", THREAD)

    assert result == {"removed": 1, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    # a. the agent checkpoint — adelete_thread asked to forget exactly this thread.
    assert checkpoint_saver.deleted == [THREAD]
    # b. the answer record itself.
    assert settings.keyspace.record_key("m0") not in record_redis._hashes
    # c. both thread indexes.
    assert settings.keyspace.thread_index_key("chat", THREAD) not in record_redis._zsets
    assert THREAD not in record_redis._zsets.get(settings.keyspace.route_threads_key("chat"), {})
    # Forgetting is absolute: a re-run of a now-empty id on its own route succeeds with
    # removed=0 and forgets the checkpoint again, never a 404.
    rerun = await ops.delete_conversation_thread("chat", THREAD)
    assert rerun == {"removed": 0, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    assert checkpoint_saver.deleted == [THREAD, THREAD]


async def test_delete_thread_leaves_no_store_holding_a_quoted_text(wired, record_redis, checkpoint_saver):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    store = ConversationRecordStore(ConversationsSettings())
    for record in quoting_records("chat", THREAD, "+15550001111", "+15550001111"):
        await create_record(store, record)
    assert holds_text(record_redis, QUOTED_TEXT)

    await ops.delete_conversation_thread("chat", THREAD)

    assert not holds_text(record_redis, QUOTED_TEXT)


async def test_delete_thread_forgets_the_conversation_kept_in_a_store_named_by_a_variable(
    wired, record_redis, checkpoint_saver, model_call_savers, monkeypatch
):
    async def _saved_call(_kind: str, _name: str) -> PresetBody:
        return PresetBody(
            base_tool="model_call", description="d", fixed_kwargs={"checkpoint_provider": "!ENV ${MEMORY_STORE}"}
        )

    monkeypatch.setenv("MEMORY_STORE", "kept")
    monkeypatch.setattr(thread_store, "active_target_candidate_body", _saved_call)
    route = ApiConversationRoute(
        owner="svc",
        runs_as_fingerprint="fp-1",
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="saved",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    await record_turn_memory(route, THREAD)

    await ops.delete_conversation_thread("chat", THREAD)

    assert {name: len(saver.deleted) for name, saver in model_call_savers.items()} == {"kept": 1}


async def test_delete_never_seen_thread_on_its_route_forgets_the_checkpoint_with_removed_zero(
    wired, record_redis, checkpoint_saver
):
    # Forgetting is absolute: an id on its own route that the index never held is not a 404 —
    # it succeeds with removed=0 and its checkpoint is deleted regardless, so an aged-out
    # thread whose records already lapsed is still forgotten in agent memory.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    result = await ops.delete_conversation_thread("chat", "bridge:chat:never")

    assert result == {"removed": 0, "route_name": "chat", "thread_id": "bridge:chat:never", "states_erased": 0}
    assert checkpoint_saver.deleted == ["bridge:chat:never"]


async def test_delete_thread_rejects_a_foreign_route_prefix_and_forgets_no_checkpoint(
    wired, record_redis, checkpoint_saver
):
    # A route-keyed id must carry the named route's ``bridge:{route_name}:`` prefix. An id of
    # another route (prefix mismatch) is a loud 400 — the guard stopping a delete on one route
    # from wiping another route's memory — and the checkpoint is never touched.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    with pytest.raises(BadRequestError, match="not a thread of route 'chat'"):
        await ops.delete_conversation_thread("chat", "bridge:other:+15550001111")
    assert checkpoint_saver.deleted == []


async def test_delete_thread_with_a_turn_in_flight_is_a_409(wired, record_redis, checkpoint_saver):
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await _seed_accepted(message_id="live", route_name="chat", thread_id=THREAD)
    settings = ConversationsSettings()

    with pytest.raises(ConflictError, match="turn in flight") as refused:
        await ops.delete_conversation_thread("chat", THREAD)
    assert refused.value.extra == {}
    # Refused before any teardown: the intake record stands and the checkpoint is untouched.
    assert checkpoint_saver.deleted == []
    assert settings.keyspace.record_key("live") in record_redis._hashes
    assert settings.keyspace.thread_index_key("chat", THREAD) in record_redis._zsets


@in_virtual_time
async def test_delete_thread_waits_behind_an_in_flight_operator_send(wired, record_redis, checkpoint_saver):
    # The thread delete's teardown takes the thread's per-thread FIFO — the SAME lock an
    # operator send and an in-flight turn hold — so a delete cannot interleave an in-flight
    # operator send's checkpoint + record writes: it lands only once the holder releases.
    import asyncio

    from tai42_skeleton.conversations import caps as caps_module

    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)

    caps_module._CAPS_CACHE.clear()
    caps = caps_module.get_turn_caps()
    holding = asyncio.Event()
    release = asyncio.Event()

    holder = asyncio.create_task(hold_thread_turn(caps, THREAD, holding, release))
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)

    delete = asyncio.create_task(ops.delete_conversation_thread("chat", THREAD))
    # While the holder keeps the thread, the delete is blocked before any teardown: the
    # checkpoint is untouched.
    await asyncio.sleep(0.05)
    assert not delete.done()
    assert checkpoint_saver.deleted == []

    # The holder releases the thread; only now does the delete's teardown proceed.
    release.set()
    await holder
    result = await delete

    assert result == {"removed": 1, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    assert checkpoint_saver.deleted == [THREAD]


@in_virtual_time
async def test_delete_thread_rechecks_the_live_intake_under_the_lock(wired, record_redis, checkpoint_saver):
    # The in-flight guard is checked AGAIN under the FIFO: an intake admitted after the cheap
    # outer check but before the delete holds the lock is caught in-lock and 409s, so its turn
    # — queued behind the delete's lock — never runs after the teardown and re-creates the
    # checkpoint. Deterministic simulation: a holder pins the lock, the delete passes the outer
    # check and blocks on it, an accepted intake is seeded while it waits, then the holder
    # releases and the delete's in-lock re-check finds the intake.
    import asyncio

    from tai42_skeleton.conversations import caps as caps_module

    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)

    caps_module._CAPS_CACHE.clear()
    caps = caps_module.get_turn_caps()
    holding = asyncio.Event()
    release = asyncio.Event()

    holder = asyncio.create_task(hold_thread_turn(caps, THREAD, holding, release))
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)

    delete = asyncio.create_task(ops.delete_conversation_thread("chat", THREAD))
    # The delete clears the outer check (no live intake yet) and blocks on the held lock: it is
    # alive and has torn nothing down.
    await asyncio.sleep(0.05)
    assert not delete.done()
    assert checkpoint_saver.deleted == []

    # A turn is admitted while the delete waits behind the lock.
    await _seed_accepted(message_id="slipped-in", route_name="chat", thread_id=THREAD)

    release.set()
    await holder
    # The delete acquires the lock, re-checks, and refuses — from within the lock, never a
    # teardown that would strand the admitted turn's memory half-forgotten.
    with pytest.raises(ConflictError, match="turn in flight") as refused:
        await delete
    assert refused.value.extra == {}
    assert checkpoint_saver.deleted == []
    settings = ConversationsSettings()
    assert settings.keyspace.record_key("m0") in record_redis._hashes
    assert settings.keyspace.thread_index_key("chat", THREAD) in record_redis._zsets


async def test_delete_thread_ignores_a_live_intake_on_another_thread(wired, record_redis, checkpoint_saver):
    # An accepted record holding a LIVE lease on a DIFFERENT thread is not a turn in flight on
    # this one, so the delete proceeds.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    await _seed_accepted(message_id="elsewhere", route_name="chat", thread_id="bridge:chat:+15559990000")

    result = await ops.delete_conversation_thread("chat", THREAD)
    assert result["removed"] == 1
    assert checkpoint_saver.deleted == [THREAD]


async def test_delete_thread_proceeds_when_the_target_thread_intake_lease_has_lapsed(
    wired, record_redis, checkpoint_saver
):
    # An accepted record ON THE TARGET THREAD whose intake lease has LAPSED is not a turn in
    # flight: its worker is gone, so the delete proceeds and forgets the memory. Pins the
    # ``expiry > now`` liveness comparison — inverting it would 409 this dead lease.
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await _seed_accepted(message_id="lapsed", route_name="chat", thread_id=THREAD)
    settings = ConversationsSettings()
    # Force the stored lease expiry into the past — the way records.py reads it is
    # ``float(expiry) > now``, so a past expiry is a dead lease.
    record_redis._hashes[settings.keyspace.record_key("lapsed")]["intake_claim"] = f"tok:{time.time() - 3600}"

    result = await ops.delete_conversation_thread("chat", THREAD)

    assert result == {"removed": 1, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    assert checkpoint_saver.deleted == [THREAD]


async def test_delete_person_thread_clears_every_route_index(wired, record_redis, checkpoint_saver, monkeypatch):
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    person = Person(
        person_id="p1",
        target_kind="tool",
        target_name="echo-tool",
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

    record_redis.seed_person(person)

    settings = ConversationsSettings()
    record_redis.seed_route("chat-a")
    record_redis.seed_route("chat-b")
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    await seed_delivered_record(message_id="pb", route_name="chat-b", thread_id=PERSON_THREAD)

    # The supplied route governs authz only; the delete spans every route the person wrote under.
    result = await ops.delete_conversation_thread("chat-a", PERSON_THREAD)

    assert result == {"removed": 2, "route_name": "chat-a", "thread_id": PERSON_THREAD, "states_erased": 0}
    # One aggregated checkpoint thread, forgotten once.
    assert checkpoint_saver.deleted == [PERSON_THREAD]
    # Every route index that carried the thread is reclaimed — else a member strands under one.
    for route_name in ("chat-a", "chat-b"):
        assert settings.keyspace.thread_index_key(route_name, PERSON_THREAD) not in record_redis._zsets
        assert PERSON_THREAD not in record_redis._zsets.get(settings.keyspace.route_threads_key(route_name), {})


async def test_delete_person_thread_404s_when_the_route_is_not_the_persons(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    person = Person(
        person_id="p1",
        target_kind="tool",
        target_name="echo-tool",
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=["chat-a"],
                our_identity="+1",
                address="+1",
                linked_at=datetime.now(UTC),
            )
        ],
    )

    record_redis.seed_person(person)

    with pytest.raises(NotFoundError):
        await ops.delete_conversation_thread("chat-b", PERSON_THREAD)
    assert checkpoint_saver.deleted == []


async def test_delete_person_thread_with_a_turn_in_flight_is_a_409(wired, record_redis, checkpoint_saver, monkeypatch):
    # The in-flight guard reads the aggregated ``bridge:@person:{id}`` key an accepted record
    # carries, so a turn running on any of the person's routes refuses the delete before any
    # teardown — else its completion re-stamps a route index behind the drop.
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    person = Person(
        person_id="p1",
        target_kind="tool",
        target_name="echo-tool",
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

    record_redis.seed_person(person)

    settings = ConversationsSettings()
    record_redis.seed_route("chat-a")
    record_redis.seed_route("chat-b")
    await _seed_accepted(message_id="plive", route_name="chat-a", thread_id=PERSON_THREAD)

    with pytest.raises(ConflictError, match="turn in flight") as refused:
        await ops.delete_conversation_thread("chat-a", PERSON_THREAD)
    assert refused.value.extra == {}
    # Refused before any teardown: the intake record stands, the checkpoint is untouched.
    assert checkpoint_saver.deleted == []
    assert settings.keyspace.record_key("plive") in record_redis._hashes
    assert settings.keyspace.thread_index_key("chat-a", PERSON_THREAD) in record_redis._zsets


async def test_an_interrupted_thread_delete_is_finished_by_a_retry_not_404d(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    # The reclamation runs after the checkpoint delete, so a redis blip mid-drop strands the
    # records/indexes it had not reached. A retry re-runs it and FINISHES, never a 404 that
    # would leave those keys stranded (neither thread index carries a TTL).
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="r0", route_name="chat", thread_id=THREAD)
    await seed_delivered_record(message_id="r1", route_name="chat", thread_id=THREAD)
    settings = ConversationsSettings()

    inner_eval = record_redis.eval
    state = {"blown": False}

    async def _eval_blows_once(script, numkeys, *args):
        if "conversations:record:delete" in script and not state["blown"]:
            state["blown"] = True
            raise TimeoutError("redis blip mid-drop")
        return await inner_eval(script, numkeys, *args)

    monkeypatch.setattr(record_redis, "eval", _eval_blows_once)

    with pytest.raises(TimeoutError):
        await ops.delete_conversation_thread("chat", THREAD)
    # The checkpoint went first, and the thread index survives holding the un-reclaimed work.
    assert checkpoint_saver.deleted == [THREAD]
    assert settings.keyspace.thread_index_key("chat", THREAD) in record_redis._zsets

    result = await ops.delete_conversation_thread("chat", THREAD)

    # Not a 404: the retry finished the reclamation.
    assert result["removed"] == 2
    assert result["thread_id"] == THREAD
    assert settings.keyspace.thread_index_key("chat", THREAD) not in record_redis._zsets
    # The checkpoint delete is idempotent under the re-run.
    assert checkpoint_saver.deleted == [THREAD, THREAD]


def test_delete_result_models_carry_a_required_states_erased_count():
    thread = ThreadDeleteResult(removed=1, route_name="chat", thread_id="bridge:chat:x", states_erased=2)
    assert thread.states_erased == 2
    person = PersonDeleteResult(person_id="p1", removed=1, erased=True, states_erased=3, absorbed_person_ids=[])
    assert person.states_erased == 3
    # The field is required: a result that omits the count is a loud validation error, never a
    # silent default that would mask a door that forgot to forget state.
    with pytest.raises(ValidationError):
        ThreadDeleteResult(removed=1, route_name="chat", thread_id="bridge:chat:x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        PersonDeleteResult(person_id="p1", removed=1, erased=True)  # type: ignore[call-arg]


async def test_delete_thread_rejects_a_blank_thread_id(wired):
    with pytest.raises(BadRequestError, match="thread_id"):
        await ops.delete_conversation_thread("chat", "   ")


async def test_delete_thread_rejects_a_bad_route_slug(wired):
    with pytest.raises(BadRequestError, match="route_name"):
        await ops.delete_conversation_thread("Chat Room", THREAD)


# -- the parked-ask cascade (parked-ask orphaned by thread/person deletion) --


async def test_delete_thread_cascade_cancels_a_parked_ask(wired, record_redis, checkpoint_saver, interactions_parks):
    store, fake = interactions_parks
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    await _seed_park(store, fake, interaction_id="i1", group_id="g1", thread_id=THREAD)
    # A park on an UNRELATED thread must survive the delete untouched.
    other_thread = "bridge:chat:+15559990000"
    await _seed_park(store, fake, interaction_id="keep", group_id="kg", thread_id=other_thread)

    result = await ops.delete_conversation_thread("chat", THREAD)

    assert result == {"removed": 1, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    await _assert_park_cancelled(store, fake, interaction_id="i1", thread_id=THREAD)
    # The unrelated thread's park is fully intact.
    assert await store.get_state(fake, "keep") is not None
    assert await fake.smembers(store.thread_parks_key(other_thread)) == {"keep"}


async def test_delete_thread_cascade_is_idempotent_on_rerun(wired, record_redis, checkpoint_saver, interactions_parks):
    store, fake = interactions_parks
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo-tool",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    await _seed_park(store, fake, interaction_id="i1", group_id="g1", thread_id=THREAD)

    await ops.delete_conversation_thread("chat", THREAD)
    # A retry of the absolute-forget delete re-runs the cascade cleanly (a no-op second time).
    rerun = await ops.delete_conversation_thread("chat", THREAD)
    assert rerun == {"removed": 0, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    await _assert_park_cancelled(store, fake, interaction_id="i1", thread_id=THREAD)


async def test_delete_person_cascade_cancels_a_parked_ask(
    wired, record_redis, checkpoint_saver, interactions_parks, monkeypatch
):
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    store, fake = interactions_parks
    person = Person(
        person_id="p1",
        target_kind="tool",
        target_name="echo-tool",
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=["chat-a"],
                our_identity="+1",
                address="+1000",
                linked_at=datetime.now(UTC),
            ),
        ],
    )

    record_redis.seed_person(person)
    record_redis.seed_route("chat-a")
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    await _seed_park(store, fake, interaction_id="i1", group_id="g1", thread_id=PERSON_THREAD)

    result = await ops.delete_conversation_person("p1")

    assert result == {"person_id": "p1", "removed": 1, "erased": True, "states_erased": 0, "absorbed_person_ids": []}
    await _assert_park_cancelled(store, fake, interaction_id="i1", thread_id=PERSON_THREAD)


@pytest.mark.usefixtures("no_database")
async def test_a_person_of_a_tool_route_is_erased_on_a_deployment_with_no_database(
    wired, record_redis, checkpoint_saver
):
    person = standing_person("p1", "chat", target_name="echo-tool").model_copy(update={"target_kind": "tool"})
    record_redis.seed_person(person)
    record_redis.seed_route("chat")
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=PERSON_THREAD)

    result = await ops.delete_conversation_person("p1")

    assert (result["removed"], result["erased"]) == (1, True)
    assert checkpoint_saver.deleted == [PERSON_THREAD]


async def _agent_route(route_name: str = "chat") -> None:
    await ops.create_conversation_route(
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )


def _closes(
    monkeypatch: pytest.MonkeyPatch,
    entry: str | dict[tuple[str, str], str] | None,
    *,
    running: frozenset[str] = frozenset(),
    not_owned: frozenset[str] = frozenset(),
) -> list[tuple]:
    """Every address's session is ``entry``, or a route's address's its own in ``entry`` by ``(route, address)``; a
    session in ``running`` has a turn running, one in ``not_owned`` the caller does not reach; none owes a reply; its
    closes are recorded."""
    closed: list[tuple] = []

    async def map_entry(kind: str, name: str, key: str) -> str | None:
        assert kind == "route"
        return entry.get((name, key)) if isinstance(entry, dict) else entry

    async def reached_session(session_id: str) -> SessionRecord:
        if session_id in not_owned:
            raise NotFoundError(f"session {session_id} is not yours or does not exist")
        state = "running" if session_id in running else "idle"
        return SessionRecord.model_construct(id=session_id, state=state, open_work={})

    async def close_reached(record: SessionRecord, force: bool) -> dict:
        closed.append((record.id, force))
        return {}

    monkeypatch.setattr(thread_sessions_module, "map_entry", map_entry)
    monkeypatch.setattr(thread_sessions_module, "reached_session", reached_session)
    monkeypatch.setattr(thread_sessions_module, "close_reached", close_reached)
    return closed


@pytest.mark.parametrize("force", [False, True])
async def test_an_agent_route_s_thread_delete_closes_its_session_then_forgets_it_and_no_checkpoint(
    wired, record_redis, checkpoint_saver, monkeypatch, force
):
    await _agent_route()
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    closed = _closes(monkeypatch, "s-1")

    result = await ops.delete_conversation_thread("chat", THREAD, force=force)

    assert closed == [("s-1", force)] * (2 if force else 1)
    assert result == {"removed": 1, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    assert checkpoint_saver.deleted == []


async def test_an_agent_route_s_thread_delete_whose_close_is_refused_forgets_nothing(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route()
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    closed = _closes(monkeypatch, "s-1", running=frozenset({"s-1"}))

    with pytest.raises(ConflictError, match="a turn is running; close with force to stop it") as refused:
        await ops.delete_conversation_thread("chat", THREAD)
    assert refused.value.extra == {"code": "close_refused"}

    assert closed == []
    assert ConversationsSettings().keyspace.record_key("m0") in record_redis._hashes
    assert checkpoint_saver.deleted == []


async def test_an_agent_route_s_thread_with_no_session_is_forgotten_with_no_close(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route()
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    closed = _closes(monkeypatch, None)

    result = await ops.delete_conversation_thread("chat", THREAD)

    assert closed == []
    assert result["removed"] == 1
    assert checkpoint_saver.deleted == []


def _person_on_two_routes():
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    return Person(
        person_id="p1",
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


_PERSON_SESSIONS = {("chat-a", "@person:p1"): "s-a", ("chat-b", "@person:p1"): "s-b"}


async def test_a_person_thread_delete_closes_the_person_s_session_on_every_route_it_spans(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route("chat-a")
    await _agent_route("chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    await seed_delivered_record(message_id="pb", route_name="chat-b", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS)

    result = await ops.delete_conversation_thread("chat-a", PERSON_THREAD)

    assert closed == [("s-a", False), ("s-b", False)]
    assert result["removed"] == 2


async def test_a_person_erase_closes_the_person_s_session_on_every_route_it_wrote_under(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route("chat-a")
    await _agent_route("chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    await seed_delivered_record(message_id="pb", route_name="chat-b", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS)

    result = await ops.delete_conversation_person("p1")

    assert closed == [("s-a", False), ("s-b", False)]
    assert (result["removed"], result["erased"]) == (2, True)


async def test_a_person_erase_whose_close_is_refused_forgets_nothing(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route("chat-a")
    await _agent_route("chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS, running=frozenset({"s-a"}))

    with pytest.raises(ConflictError) as refused:
        await ops.delete_conversation_person("p1")

    assert str(refused.value) == (
        "conversation person 'p1' is not erased while its session s-a cannot be closed: a turn is running; stop the "
        "session's turn or close it with force, then retry the erase"
    )
    assert closed == []
    assert ConversationsSettings().keyspace.record_key("pa") in record_redis._hashes
    assert checkpoint_saver.deleted == []


async def test_a_person_thread_delete_whose_second_route_s_close_is_refused_closes_and_forgets_nothing(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route("chat-a")
    await _agent_route("chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS, running=frozenset({"s-b"}))

    with pytest.raises(ConflictError, match="a turn is running; close with force to stop it") as refused:
        await ops.delete_conversation_thread("chat-a", PERSON_THREAD)
    assert refused.value.extra == {"code": "close_refused"}

    assert closed == []
    assert ConversationsSettings().keyspace.record_key("pa") in record_redis._hashes


async def test_a_person_erase_whose_second_route_s_close_is_refused_closes_and_forgets_nothing(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route("chat-a")
    await _agent_route("chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS, running=frozenset({"s-b"}))

    with pytest.raises(ConflictError, match="its session s-b cannot be closed") as refused:
        await ops.delete_conversation_person("p1")
    assert refused.value.extra == {}

    assert closed == []
    assert ConversationsSettings().keyspace.record_key("pa") in record_redis._hashes


async def test_a_person_erase_of_a_session_the_caller_does_not_own_is_its_404_and_closes_nothing(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    await _agent_route("chat-a")
    await _agent_route("chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS, not_owned=frozenset({"s-b"}))

    with pytest.raises(NotFoundError, match="session s-b is not yours or does not exist"):
        await ops.delete_conversation_person("p1")

    assert closed == []
    assert ConversationsSettings().keyspace.record_key("pa") in record_redis._hashes


async def _session_route(monkeypatch: pytest.MonkeyPatch, route_name: str = "chat") -> None:
    """A route whose target is the session ``s-t`` of the route's owner."""

    sessions_owned_by(monkeypatch, DEPLOYMENT_PRINCIPAL)
    await ops.create_conversation_route(
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="session",
        target_name="s-t",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )


@pytest.mark.parametrize("force", [False, True])
async def test_a_session_route_s_thread_delete_closes_nothing_and_forgets_the_thread(
    wired, record_redis, checkpoint_saver, monkeypatch, force
):
    await _session_route(monkeypatch)
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    closed = _closes(monkeypatch, "s-t", running=frozenset({"s-t"}))

    result = await ops.delete_conversation_thread("chat", THREAD, force=force)

    assert closed == []
    assert result == {"removed": 1, "route_name": "chat", "thread_id": THREAD, "states_erased": 0}
    assert ConversationsSettings().keyspace.record_key("m0") not in record_redis._hashes
    assert checkpoint_saver.deleted == []


@pytest.mark.parametrize("force", [False, True])
async def test_a_person_thread_delete_closes_only_the_agent_route_s_session(
    wired, record_redis, checkpoint_saver, monkeypatch, force
):
    await _agent_route("chat-a")
    await _session_route(monkeypatch, "chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    await seed_delivered_record(message_id="pb", route_name="chat-b", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS, running=frozenset({"s-b"}))

    result = await ops.delete_conversation_thread("chat-b", PERSON_THREAD, force=force)

    assert closed == [("s-a", force)] * (2 if force else 1)
    assert result["removed"] == 2


async def test_a_person_erase_closes_only_the_agent_route_s_session(wired, record_redis, checkpoint_saver, monkeypatch):
    await _agent_route("chat-a")
    await _session_route(monkeypatch, "chat-b")
    record_redis.seed_person(_person_on_two_routes())
    await seed_delivered_record(message_id="pa", route_name="chat-a", thread_id=PERSON_THREAD)
    await seed_delivered_record(message_id="pb", route_name="chat-b", thread_id=PERSON_THREAD)
    closed = _closes(monkeypatch, _PERSON_SESSIONS, running=frozenset({"s-b"}))

    result = await ops.delete_conversation_person("p1")

    assert closed == [("s-a", False)]
    assert (result["removed"], result["erased"]) == (2, True)


@in_virtual_time
async def test_an_agent_route_s_thread_delete_refused_by_the_recheck_under_the_lock_closes_nothing(
    wired, record_redis, checkpoint_saver, monkeypatch
):
    import asyncio

    from tai42_skeleton.conversations import caps as caps_module

    await _agent_route()
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    closed = _closes(monkeypatch, "s-1")
    caps_module._CAPS_CACHE.clear()
    caps = caps_module.get_turn_caps()
    holding = asyncio.Event()
    release = asyncio.Event()
    holder = asyncio.create_task(hold_thread_turn(caps, THREAD, holding, release))
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)

    delete = asyncio.create_task(ops.delete_conversation_thread("chat", THREAD))
    await asyncio.sleep(0.05)
    await _seed_accepted(message_id="slipped-in", route_name="chat", thread_id=THREAD)
    release.set()
    await holder

    with pytest.raises(ConflictError, match="turn in flight") as refused:
        await delete
    assert refused.value.extra == {}
    assert closed == []
