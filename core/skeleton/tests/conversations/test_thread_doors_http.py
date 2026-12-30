"""The thread read doors' HTTP edge: the paging query guard and the transcript's
``?thread_id=``.

An api-door thread id carries the ``{principal}/{end user}`` address, and the principal is
percent-encoded — so the id round-trips only as a query value: sent raw in a path the server
decodes it before routing, sent encoded the access-control path canonicalizer reads it as a
doubly-encoded byte. The operations themselves are covered in ``test_read_doors``.
"""

from __future__ import annotations

import importlib
import time
from urllib.parse import quote

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.sessions import SessionRecord
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.persons import ConversationPersonStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.operations import operation_metadata_of
from tai42_skeleton.operations.conversations import get_conversation_thread_mode

from .._fakes.access_control_gate import set_access_control
from .conftest import RecordingSaver, ResolvedCaller, conversations_router, create_record, standing_person
from .fake_record_redis import FakeRecordRedis
from .read_doors_harness import READ_ROUTE, RoutingRowsManager

#: An OIDC-minted principal — the case a path-borne id cannot carry at all.
_PRINCIPAL = "oidc:google:1234"
_THREAD = f"bridge:chat:{quote(_PRINCIPAL, safe='')}/user-7"


@pytest.fixture
def client(monkeypatch) -> TestClient:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    # The doors read ``get_conversations_manager`` and ``resolve_caller`` through the
    # ``operations.conversations`` package they were imported as part of (their module-level
    # ``_pkg`` binding), so both are patched on THAT package object — the one the registered
    # handler reads through. Reaching it via the handler's own ``__globals__`` keeps the patch
    # on the handler's package generation even after an operation-leaf reload swaps the package
    # in sys.modules. The records module is patched where sys.modules holds it (what the door
    # body imports at call time).
    fake = FakeRecordRedis()
    # The create writes the thread indexes only while the route still routes.
    fake.seed_route("chat")
    monkeypatch.setattr(
        importlib.import_module("tai42_skeleton.conversations.records"),
        "client_ctx",
        client_ctx_yielding(fake),
    )
    router = conversations_router()
    # The deployment's own principal owns every route with access control off: the one check admits the
    # route reads.
    set_access_control(monkeypatch, enable=False)

    async def _resolve():
        return ResolvedCaller("root", is_admin=True)

    seam_pkg = router._delete_conversation_thread_op.__globals__["_pkg"]
    monkeypatch.setattr(seam_pkg, "get_conversations_manager", lambda: RoutingRowsManager())
    monkeypatch.setattr(seam_pkg, "resolve_caller", _resolve)
    routes = [
        Route("/api/conversations/{route_name}/threads", router.list_conversation_threads, methods=["GET"]),
        Route("/api/conversations/{route_name}/transcript", router.get_conversation_thread, methods=["GET"]),
        Route("/api/conversations/{route_name}/thread/mode", router.get_conversation_thread_mode, methods=["GET"]),
        Route(
            "/api/conversations/{route_name}/messages/search",
            router.search_conversation_messages,
            methods=["GET"],
        ),
    ]
    return TestClient(Starlette(routes=routes))


async def _seed() -> None:
    """One api-door record, written through the store the doors read."""
    store_cls = importlib.import_module("tai42_skeleton.conversations.records").ConversationRecordStore
    now = time.time()
    await create_record(
        store_cls(ConversationsSettings()),
        ConversationRecord(
            message_id="t0",
            route_name="chat",
            door="api:conversations-messages",
            thread_id=_THREAD,
            client_address=f"{quote(_PRINCIPAL, safe='')}/user-7",
            caller_principal=_PRINCIPAL,
            callback_url="https://cb.example/x",
            origin="client",
            inbound_text="ask t0",
            answer_status="answered",
            answer="the answer",
            delivery_status=DeliveryStatus.DELIVERED,
            created_at=now,
            updated_at=now,
        ),
    )


async def test_a_thread_id_holding_an_encoded_principal_round_trips_the_query(client):
    await _seed()

    response = client.get("/api/conversations/chat/transcript", params={"thread_id": _THREAD})

    assert response.status_code == 200
    assert [item["message_id"] for item in response.json()["data"]["items"]] == ["t0"]


async def test_the_transcript_serves_the_tail_order(client):
    await _seed()

    response = client.get("/api/conversations/chat/transcript", params={"thread_id": _THREAD, "order": "desc"})

    assert response.status_code == 200
    assert response.json()["data"]["order"] == "desc"


@pytest.mark.parametrize(
    ("query", "member", "refusal"),
    [
        ({}, "thread_id", "missing"),
        ({"thread_id": ""}, "thread_id", "string_too_short"),
        ({"thread_id": " "}, "thread_id", "string_pattern_mismatch"),
        ({"thread_id": _THREAD, "order": "newest"}, "order", "literal_error"),
        ({"thread_id": _THREAD, "page_size": "0"}, "page_size", "greater_than_equal"),
        ({"thread_id": _THREAD, "page_size": "many"}, "page_size", "int_parsing"),
    ],
)
async def test_a_transcript_query_its_model_refuses_is_a_422_naming_the_member(client, query, member, refusal):
    response = client.get("/api/conversations/chat/transcript", params=query)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid query parameters", "fields": [{"loc": [member], "type": refusal}]}


@pytest.mark.parametrize(
    ("query", "refusal"),
    [({}, "missing"), ({"thread_id": ""}, "string_too_short"), ({"thread_id": " "}, "string_pattern_mismatch")],
)
async def test_a_mode_read_naming_no_thread_is_a_422_naming_the_member(client, query, refusal):
    response = client.get("/api/conversations/chat/thread/mode", params=query)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid query parameters", "fields": [{"loc": ["thread_id"], "type": refusal}]}


def test_the_mode_read_declares_the_thread_it_requires():
    declared = operation_metadata_of(get_conversation_thread_mode).query_model

    assert declared is not None
    assert declared.model_json_schema()["required"] == ["thread_id"]


async def test_the_thread_listing_answers_the_envelope(client):
    await _seed()

    response = client.get("/api/conversations/chat/threads?page_size=1")

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["items"][0]["thread_id"] == _THREAD
    assert body["page_size"] == 1
    assert body["next_cursor"] is None
    # The envelope carries the LOUD truncation flag; an unfiltered listing is never truncated.
    assert body["truncated"] is False


async def test_the_thread_listing_rejects_an_unknown_status_at_the_edge(client):
    await _seed()

    response = client.get("/api/conversations/chat/threads?status=nope")

    assert response.status_code == 400
    assert "status must be one of" in response.json()["error"]


async def test_the_thread_listing_filters_by_status_over_the_query(client):
    await _seed()

    match = client.get("/api/conversations/chat/threads?status=delivered")
    miss = client.get("/api/conversations/chat/threads?status=failed")

    assert [item["thread_id"] for item in match.json()["data"]["items"]] == [_THREAD]
    assert miss.json()["data"]["items"] == []


async def test_the_message_search_leg_answers_the_envelope(client):
    await _seed()

    hit = client.get("/api/conversations/chat/messages/search", params={"q": "the answer"})
    miss = client.get("/api/conversations/chat/messages/search", params={"q": "zzz-none"})

    assert hit.status_code == 200
    body = hit.json()["data"]
    assert [item["message_id"] for item in body["items"]] == ["t0"]
    assert body["truncated"] is False
    assert miss.json()["data"]["items"] == []


@pytest.mark.parametrize(
    ("query", "member", "refusal"),
    [
        ({}, "q", "missing"),
        ({"q": ""}, "q", "string_too_short"),
        ({"q": " "}, "q", "string_pattern_mismatch"),
        ({"q": "widget", "page_size": "0"}, "page_size", "greater_than_equal"),
    ],
)
async def test_a_message_search_query_its_model_refuses_is_a_422_naming_the_member(client, query, member, refusal):
    response = client.get("/api/conversations/chat/messages/search", params=query)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid query parameters", "fields": [{"loc": [member], "type": refusal}]}


async def test_the_transcript_q_filters_over_the_query(client):
    await _seed()

    hit = client.get("/api/conversations/chat/transcript", params={"thread_id": _THREAD, "q": "the answer"})
    miss = client.get("/api/conversations/chat/transcript", params={"thread_id": _THREAD, "q": "zzz-none"})

    assert [item["message_id"] for item in hit.json()["data"]["items"]] == ["t0"]
    assert hit.json()["data"]["truncated"] is False
    # A search that matches nothing in a real thread is an empty page, never a 404.
    assert miss.status_code == 200
    assert miss.json()["data"]["items"] == []


@pytest.mark.parametrize(
    ("query", "refusal"), [("page_size=many", "int_parsing"), ("page_size=0", "greater_than_equal")]
)
async def test_a_thread_listing_query_its_model_refuses_is_a_422_naming_the_member(client, query, refusal):
    response = client.get(f"/api/conversations/chat/threads?{query}")

    assert response.status_code == 422
    assert response.json() == {"error": "invalid query parameters", "fields": [{"loc": ["page_size"], "type": refusal}]}


async def test_a_malformed_cursor_is_a_loud_400(client):
    response = client.get("/api/conversations/chat/threads?cursor=not-a-cursor")

    assert response.status_code == 400
    assert "'cursor' is malformed" in response.json()["error"]


# -- the item-level thread delete door ------------------------------------------------------

_DELETE_THREAD = "bridge:chat:+15550001111"


@pytest.fixture
def delete_client(monkeypatch, checkpoint_saver: RecordingSaver) -> tuple[TestClient, RecordingSaver]:
    """The delete door mounted over the same fake redis, with the checkpoint access path
    stubbed so the door's memory delete is captured rather than dialled at a real provider."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    fake.seed_route("chat")
    ctx = client_ctx_yielding(fake)
    monkeypatch.setattr(importlib.import_module("tai42_skeleton.conversations.records"), "client_ctx", ctx)
    monkeypatch.setattr(importlib.import_module("tai42_skeleton.utils.redis_lease"), "client_ctx", ctx)
    monkeypatch.setattr(importlib.import_module("tai42_skeleton.conversations.persons"), "client_ctx", ctx)
    router = conversations_router()

    seam_pkg = router._delete_conversation_thread_op.__globals__["_pkg"]
    # A tool route: its thread's forget deletes the thread's checkpoint.
    tool_route = READ_ROUTE.model_copy(update={"target_kind": "tool", "target_name": "echo-tool"})
    monkeypatch.setattr(seam_pkg, "get_conversations_manager", lambda: RoutingRowsManager(tool_route))

    routes = [
        Route(
            "/api/conversations/{route_name}/thread",
            router.delete_conversation_thread,
            methods=["DELETE"],
        )
    ]
    return TestClient(Starlette(routes=routes)), checkpoint_saver


async def _seed_channel_record(
    message_id: str, thread_id: str, *, status: DeliveryStatus, intake_token: str | None
) -> None:
    store_cls = importlib.import_module("tai42_skeleton.conversations.records").ConversationRecordStore
    now = time.time()
    answered = status is DeliveryStatus.DELIVERED
    await create_record(
        store_cls(ConversationsSettings()),
        ConversationRecord(
            message_id=message_id,
            route_name="chat",
            door="channel:twilio",
            thread_id=thread_id,
            client_address="+15550001111",
            our_identity="+15550001111",
            origin="client",
            inbound_text="ask",
            answer_status="answered" if answered else None,
            answer="the answer" if answered else None,
            delivery_status=status,
            created_at=now,
            updated_at=now,
        ),
        intake_token=intake_token,
    )


async def test_delete_thread_door_answers_200_and_forgets_the_memory(delete_client):
    client, saver = delete_client
    await _seed_channel_record("d0", _DELETE_THREAD, status=DeliveryStatus.DELIVERED, intake_token=None)

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": _DELETE_THREAD})

    assert response.status_code == 200
    assert response.json()["data"] == {
        "removed": 1,
        "route_name": "chat",
        "thread_id": _DELETE_THREAD,
        "states_erased": 0,
    }
    assert saver.deleted == [_DELETE_THREAD]


@pytest.mark.usefixtures("no_database")
async def test_delete_thread_door_forgets_a_tool_route_s_thread_on_a_deployment_with_no_database(delete_client):
    client, saver = delete_client
    await _seed_channel_record("d0", _DELETE_THREAD, status=DeliveryStatus.DELIVERED, intake_token=None)

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": _DELETE_THREAD})

    assert response.status_code == 200, response.text
    assert response.json()["data"]["removed"] == 1
    assert saver.deleted == [_DELETE_THREAD]


async def test_delete_thread_door_round_trips_a_slash_bearing_id_through_the_query(delete_client):
    # An api-door id carries a ``/`` (the ``{principal}/{end user}`` address) that no path
    # spelling round-trips; the query value reaches the door verbatim.
    client, saver = delete_client
    await _seed()

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": _THREAD})

    assert response.status_code == 200
    assert response.json()["data"]["thread_id"] == _THREAD
    assert saver.deleted == [_THREAD]


@pytest.mark.parametrize(
    ("query", "refusal"),
    [("", "missing"), ("?thread_id=", "string_too_short"), ("?thread_id=%20", "string_pattern_mismatch")],
)
async def test_delete_thread_door_with_no_thread_id_is_a_422_naming_it(delete_client, query, refusal):
    client, saver = delete_client

    response = client.delete(f"/api/conversations/chat/thread{query}")

    assert response.status_code == 422
    assert response.json() == {
        "error": "invalid query parameters",
        "fields": [{"loc": ["thread_id"], "type": refusal}],
    }
    assert saver.deleted == []


async def test_delete_thread_door_answers_200_removed_zero_for_a_never_seen_thread(delete_client):
    # Forgetting is absolute: a route-keyed id its index never held is not a 404 — the door
    # answers 200 removed=0 and forgets the checkpoint anyway.
    client, saver = delete_client

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": "bridge:chat:never"})

    assert response.status_code == 200
    assert response.json()["data"] == {
        "removed": 0,
        "route_name": "chat",
        "thread_id": "bridge:chat:never",
        "states_erased": 0,
    }
    assert saver.deleted == ["bridge:chat:never"]


async def test_delete_thread_door_answers_400_for_a_foreign_route_prefix(delete_client):
    # A route-keyed id must carry the named route's ``bridge:{route_name}:`` prefix; an id of
    # another route is a 400 and the checkpoint is never touched.
    client, saver = delete_client

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": "bridge:other:+15550001111"})

    assert response.status_code == 400
    assert saver.deleted == []


async def test_delete_thread_door_answers_409_for_a_turn_in_flight(delete_client):
    client, saver = delete_client
    await _seed_channel_record("live", _DELETE_THREAD, status=DeliveryStatus.ACCEPTED, intake_token="tok")

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": _DELETE_THREAD})

    assert response.status_code == 409
    assert "turn in flight" in response.json()["error"]
    assert saver.deleted == []


async def test_delete_thread_door_answers_503_when_a_foreign_worker_holds_the_lease(delete_client, monkeypatch):
    # A sibling worker holds the thread's cross-worker lease. As a live-caller sync door the
    # delete bounds its acquisition, so it answers a clean, retriable 503 rather than blocking
    # past the proxy timeout; nothing is torn down while it waits.
    client, saver = delete_client
    monkeypatch.setenv("CONVERSATIONS_SYNC_DOOR_WAIT_SECONDS", "0.1")
    caps_module._CAPS_CACHE.clear()

    key = ConversationsSettings().keyspace.thread_lease_key(_DELETE_THREAD)
    tl = importlib.import_module("tai42_skeleton.utils.redis_lease")
    async with tl.client_ctx(object, None) as r:
        await r.set(key, "foreign-token", px=120_000, nx=True)

    response = client.delete("/api/conversations/chat/thread", params={"thread_id": _DELETE_THREAD})

    assert response.status_code == 503
    assert "busy with an in-flight turn" in response.json()["error"]
    assert saver.deleted == []


# -- the person-erase door ------------------------------------------------------------------


@pytest.fixture
def person_delete_client(
    monkeypatch, checkpoint_saver: RecordingSaver
) -> tuple[TestClient, RecordingSaver, FakeRecordRedis]:
    """The person-erase door mounted over the same fake redis (records AND the person store
    share it), with the checkpoint access path stubbed so the aggregated thread's memory
    delete is captured rather than dialled at a real provider. Answers the client, the saver and
    the fake redis."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    fake.seed_route("chat")
    ctx = client_ctx_yielding(fake)
    monkeypatch.setattr(importlib.import_module("tai42_skeleton.conversations.records"), "client_ctx", ctx)
    monkeypatch.setattr(importlib.import_module("tai42_skeleton.conversations.persons"), "client_ctx", ctx)
    monkeypatch.setattr(importlib.import_module("tai42_skeleton.utils.redis_lease"), "client_ctx", ctx)
    router = conversations_router()

    seam_pkg = router._delete_conversation_person_op.__globals__["_pkg"]
    monkeypatch.setattr(seam_pkg, "get_conversations_manager", lambda: RoutingRowsManager())

    routes = [Route("/api/conversations/persons/{person_id}", router.delete_conversation_person, methods=["DELETE"])]
    return TestClient(Starlette(routes=routes), raise_server_exceptions=False), checkpoint_saver, fake


async def test_delete_person_door_erases_an_unknown_person_idempotently(person_delete_client):
    # An unknown person is not a 404: the door answers 200 erased=false and forgets the
    # aggregated checkpoint regardless (reachable from the id alone).
    client, saver, _fake = person_delete_client

    response = client.delete("/api/conversations/persons/p-unknown")

    assert response.status_code == 200
    assert response.json()["data"] == {
        "person_id": "p-unknown",
        "removed": 0,
        "erased": False,
        "states_erased": 0,
        "absorbed_person_ids": [],
    }
    assert saver.deleted == ["bridge:@person:p-unknown"]


async def test_delete_person_door_answers_the_409_naming_the_absorbing_person(person_delete_client):
    # An id a link absorbed: the door's 409 body carries the message and the survivor's id.
    client, saver, fake = person_delete_client
    settings = ConversationsSettings()
    fake._strings[settings.keyspace.person_key("s-1")] = "{}"
    fake._strings[settings.keyspace.person_absorbed_into_key("p-absorbed")] = "s-1"

    response = client.delete("/api/conversations/persons/p-absorbed")

    assert response.status_code == 409
    assert response.json() == {
        "error": "conversation person 'p-absorbed' was absorbed into person 's-1' by a link and is not erased on "
        "its own: erase 's-1', which clears 's-1' and every person it absorbed, 'p-absorbed' included",
        "absorbed_into_person_id": "s-1",
    }
    assert saver.deleted == []


async def test_delete_person_door_answers_the_409_for_a_write_that_landed_while_the_erase_ran(
    person_delete_client, monkeypatch
):
    # A write by the person in a thread its erase has not visited lands just before the final
    # step: the door answers the retryable 409 naming the write, and the person's row and erase
    # mark stand, so the retry finishes the erase.
    client, _saver, fake = person_delete_client
    settings = ConversationsSettings()
    fake.seed_person(standing_person("p-1", "chat"))
    late_thread = route_thread_id("chat", "+15550002009")
    erase = ConversationPersonStore.erase

    async def _with_a_late_write(self, person, absorbed_ids, visited):
        fake._sadd(settings.keyspace.writer_threads_key("p-1"), late_thread)
        return await erase(self, person, absorbed_ids, visited)

    monkeypatch.setattr(ConversationPersonStore, "erase", _with_a_late_write)

    response = client.delete("/api/conversations/persons/p-1")

    assert response.status_code == 409
    assert response.json() == {
        "error": f"a write by 'p-1' in the thread {late_thread!r} landed while the erase of 'p-1' ran; "
        "retry the erase, which clears that thread too",
    }
    assert fake._strings.get(settings.keyspace.person_key("p-1")) is not None
    assert fake._strings.get(settings.keyspace.person_erasing_key("p-1")) is not None


@pytest.mark.parametrize(("query", "force"), [("", False), ("&force=true", True)])
def test_the_delete_door_hands_its_force_to_the_session_s_close(delete_client, monkeypatch, query, force):
    client, checkpoint_saver = delete_client
    router = conversations_router()
    seam_pkg = router._delete_conversation_thread_op.__globals__["_pkg"]
    monkeypatch.setattr(seam_pkg, "get_conversations_manager", lambda: RoutingRowsManager(READ_ROUTE))
    closed: list[tuple[str, bool]] = []

    async def map_entry(kind: str, name: str, key: str) -> str:
        return "s-1"

    async def reached_session(session_id: str) -> SessionRecord:
        return SessionRecord.model_construct(id=session_id, state="idle", open_work={})

    async def close_reached(record: SessionRecord, force: bool) -> dict:
        closed.append((record.id, force))
        return {}

    thread_sessions = importlib.import_module("tai42_skeleton.operations.conversations.thread_sessions")
    monkeypatch.setattr(thread_sessions, "map_entry", map_entry)
    monkeypatch.setattr(thread_sessions, "reached_session", reached_session)
    monkeypatch.setattr(thread_sessions, "close_reached", close_reached)

    resp = client.delete(f"/api/conversations/chat/thread?thread_id=bridge:chat:%2B15550001111{query}")

    assert resp.status_code == 200, resp.text
    assert closed == [("s-1", force)] * (2 if force else 1)
    assert checkpoint_saver.deleted == []


def test_a_force_that_reads_as_no_boolean_is_a_422_naming_it(delete_client):
    client, checkpoint_saver = delete_client
    resp = client.delete("/api/conversations/chat/thread?thread_id=bridge:chat:%2B15550001111&force=maybe")
    assert resp.status_code == 422
    assert resp.json() == {"error": "invalid query parameters", "fields": [{"loc": ["force"], "type": "bool_parsing"}]}
    assert checkpoint_saver.deleted == []
