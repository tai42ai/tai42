"""The LINKED person's AGGREGATED transcript door and its authorization.

A ``bridge:@person:{id}`` thread's records live in one per-route index PER ROUTE; the read is
a k-way merge across them, so one full created_at-ordered history is served (never a partial
leg), and a grant-holder reads BOTH the api-leg records and the merged channel-leg records.
The read is grant-gated: any authenticated grant-holder reads it, an admin the whole records
and a non-admin the caller-safe projection. The supplied ``route_name`` must be one of the
person's routes; an unknown route is its own loud 404, and a target mismatch or a route the
person never wrote under answers the one uniform not-found."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.conversations import (
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationRoute,
    Person,
    PersonAddress,
)
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import PERSON_THREAD_PREFIX
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import NotFoundError

from .conftest import ResolvedCaller, _store, create_record, resolve_caller_as
from .fake_record_redis import FakeRecordRedis

_PERSON_ID = "P1"
_THREAD = f"{PERSON_THREAD_PREFIX}{_PERSON_ID}"


def _api_route(route_name: str) -> ConversationRoute:
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="assistant",
        runs_as="svc",
        callback_url="https://cb.example/x",
        runs_as_fingerprint="fp",
    )


def _channel_route(route_name: str) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door="channel:twilio",
        target_kind="agent",
        target_name="assistant",
        runs_as="svc",
        our_identity="+15550009999",
        runs_as_fingerprint="fp",
    )


class _DictManager(BaseConversationsManager):
    @property
    def durable(self) -> bool:
        return True

    def __init__(self, routes: dict[str, ConversationRoute]) -> None:
        super().__init__(ConversationsSettings())
        self._routes = routes

    async def rewrite_route(self, route):
        raise NotImplementedError

    async def put_route(self, route):
        raise NotImplementedError

    async def get_route(self, route_name):
        return self._routes.get(route_name)

    async def delete_route(self, route_name):
        return False

    async def list_routes(self):
        return dict(self._routes), 0


def _addr(*, door, address, routes, our_identity=None) -> PersonAddress:
    return PersonAddress(
        door=door,
        routes=list(routes),
        our_identity=our_identity,
        address=address,
        linked_at=datetime.now(UTC),
    )


def _person(addresses: list[PersonAddress]) -> Person:
    return Person(
        person_id=_PERSON_ID,
        target_kind="agent",
        target_name="assistant",
        created_at=datetime.now(UTC),
        addresses=addresses,
    )


def _person_record(
    message_id: str, route_name: str, *, door, created_at: float, caller_principal=None
) -> ConversationRecord:
    return ConversationRecord(
        message_id=message_id,
        route_name=route_name,
        door=door,
        thread_id=_THREAD,
        client_address="alice/u7" if door == "api:conversations-messages" else "+2000",
        our_identity=None if door == "api:conversations-messages" else "+15550009999",
        callback_url="https://cb.example/x" if door == "api:conversations-messages" else None,
        caller_principal=caller_principal,
        origin="client",
        inbound_text=f"ask {message_id}",
        answer_status="answered",
        answer=f"answer {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.fixture
def fake(monkeypatch) -> FakeRecordRedis:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fk = FakeRecordRedis()
    ctx = client_ctx_yielding(fk)
    monkeypatch.setattr(records_module, "client_ctx", ctx)
    monkeypatch.setattr(persons_module, "client_ctx", ctx)
    return fk


def _seed_person(fake: FakeRecordRedis, person: Person) -> None:
    fake._strings[ConversationsSettings().keyspace.person_key(person.person_id)] = person.model_dump_json()


def _wire_manager(monkeypatch, *routes: ConversationRoute) -> None:
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: _DictManager({r.route_name: r for r in routes}))


# -- records.list_person_thread_records: the k-way merge ---------------------


async def test_aggregated_read_merges_two_routes_in_both_orders(fake):
    fake.seed_route("line-a")
    fake.seed_route("line-b")
    store = _store()
    # Interleaved created_at across two routes.
    _seed_person(
        fake,
        _person(
            [
                _addr(
                    door="channel:twilio",
                    address="+2000",
                    routes=["line-a", "line-b"],
                    our_identity="+15550009999",
                )
            ]
        ),
    )
    await create_record(store, _person_record("a1", "line-a", door="channel:twilio", created_at=10.0))
    await create_record(store, _person_record("b1", "line-b", door="channel:twilio", created_at=20.0))
    await create_record(store, _person_record("a2", "line-a", door="channel:twilio", created_at=30.0))
    await create_record(store, _person_record("b2", "line-b", door="channel:twilio", created_at=40.0))

    asc, _ = await store.list_person_thread_records(["line-a", "line-b"], _THREAD, limit=10)
    assert [r.message_id for r in asc.records] == ["a1", "b1", "a2", "b2"]
    assert asc.total == 4

    desc, _ = await store.list_person_thread_records(["line-a", "line-b"], _THREAD, limit=10, newest_first=True)
    assert [r.message_id for r in desc.records] == ["b2", "a2", "b1", "a1"]


async def test_aggregated_read_pages_across_the_index_boundary(fake):
    fake.seed_route("line-a")
    fake.seed_route("line-b")
    store = _store()
    _seed_person(
        fake,
        _person(
            [
                _addr(
                    door="channel:twilio",
                    address="+2000",
                    routes=["line-a", "line-b"],
                    our_identity="+15550009999",
                )
            ]
        ),
    )
    await create_record(store, _person_record("a1", "line-a", door="channel:twilio", created_at=10.0))
    await create_record(store, _person_record("b1", "line-b", door="channel:twilio", created_at=20.0))
    await create_record(store, _person_record("a2", "line-a", door="channel:twilio", created_at=30.0))

    page1, _ = await store.list_person_thread_records(["line-a", "line-b"], _THREAD, limit=2)
    page2, _ = await store.list_person_thread_records(["line-a", "line-b"], _THREAD, limit=2, after=page1.next)
    assert [r.message_id for r in page1.records] == ["a1", "b1"]
    assert [r.message_id for r in page2.records] == ["a2"]
    assert page1.total == page2.total == 3
    assert page2.next is None


async def test_a_message_written_ahead_of_a_newest_first_aggregate_between_pages_repeats_none(fake):
    fake.seed_route("line-a")
    fake.seed_route("line-b")
    store = _store()
    _seed_person(
        fake,
        _person(
            [
                _addr(
                    door="channel:twilio",
                    address="+2000",
                    routes=["line-a", "line-b"],
                    our_identity="+15550009999",
                )
            ]
        ),
    )
    await create_record(store, _person_record("a1", "line-a", door="channel:twilio", created_at=10.0))
    await create_record(store, _person_record("b1", "line-b", door="channel:twilio", created_at=20.0))
    await create_record(store, _person_record("a2", "line-a", door="channel:twilio", created_at=30.0))
    await create_record(store, _person_record("b2", "line-b", door="channel:twilio", created_at=40.0))

    routes = ["line-a", "line-b"]
    page1, _ = await store.list_person_thread_records(routes, _THREAD, limit=2, newest_first=True)
    await create_record(store, _person_record("a9", "line-a", door="channel:twilio", created_at=90.0))
    page2, _ = await store.list_person_thread_records(routes, _THREAD, limit=2, after=page1.next, newest_first=True)
    assert [r.message_id for r in page1.records] == ["b2", "a2"]
    assert [r.message_id for r in page2.records] == ["b1", "a1"]


async def test_aggregated_read_breaks_equal_created_at_ties_deterministically(fake):
    fake.seed_route("line-a")
    fake.seed_route("line-b")
    store = _store()
    # Two routes, SAME created_at: the message_id tie-break mirrors redis equal-score order.
    _seed_person(
        fake,
        _person(
            [
                _addr(
                    door="channel:twilio",
                    address="+2000",
                    routes=["line-a", "line-b"],
                    our_identity="+15550009999",
                )
            ]
        ),
    )
    await create_record(store, _person_record("m-aaa", "line-a", door="channel:twilio", created_at=50.0))
    await create_record(store, _person_record("m-bbb", "line-b", door="channel:twilio", created_at=50.0))

    asc, _ = await store.list_person_thread_records(["line-a", "line-b"], _THREAD, limit=10)
    assert [r.message_id for r in asc.records] == ["m-aaa", "m-bbb"]
    desc, _ = await store.list_person_thread_records(["line-a", "line-b"], _THREAD, limit=10, newest_first=True)
    assert [r.message_id for r in desc.records] == ["m-bbb", "m-aaa"]


async def test_aggregated_read_of_an_empty_person_is_total_zero(fake):
    fake.seed_route("line-a")
    page, _ = await _store().list_person_thread_records(["line-a"], _THREAD, limit=10)
    assert page.total == 0
    assert page.records == []


async def test_aggregated_read_skips_a_missing_or_corrupt_row_keeping_the_total(fake):
    # A member whose record row is gone, and one whose row is unparseable, are both skipped
    # (left for the prune pass) while the indexed ``total`` still counts them.
    fake.seed_route("line-a")
    store = _store()
    _seed_person(
        fake,
        _person(
            [
                _addr(
                    door="channel:twilio",
                    address="+2000",
                    routes=["line-a", "line-b"],
                    our_identity="+15550009999",
                )
            ]
        ),
    )
    await create_record(store, _person_record("a1", "line-a", door="channel:twilio", created_at=10.0))
    settings = ConversationsSettings()
    thread_key = settings.keyspace.thread_index_key("line-a", _THREAD)
    fake._zsets.setdefault(thread_key, {})["missing"] = 20.0  # indexed, no row
    fake._zsets[thread_key]["corrupt"] = 30.0
    fake.seed_hash(settings.keyspace.record_key("corrupt"), {"data": "{}"})  # indexed, unparseable row

    page, unreadable = await store.list_person_thread_records(["line-a"], _THREAD, limit=10)
    assert [r.message_id for r in page.records] == ["a1"]
    assert page.total == 3
    assert unreadable == 2


# -- the transcript door: authz + both directions ----------------------------


async def test_api_caller_reads_both_its_api_leg_and_the_channel_leg(fake, monkeypatch):
    fake.seed_route("chat-api")
    fake.seed_route("line-b")
    store = _store()
    _seed_person(
        fake,
        _person(
            [
                _addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"]),
                _addr(
                    door="channel:twilio",
                    address="+2000",
                    routes=["line-b"],
                    our_identity="+15550009999",
                ),
            ]
        ),
    )
    await create_record(
        store,
        _person_record(
            "api-1", "chat-api", door="api:conversations-messages", caller_principal="alice", created_at=10.0
        ),
    )
    await create_record(store, _person_record("chan-1", "line-b", door="channel:twilio", created_at=20.0))
    _wire_manager(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))

    read = await ops.get_conversation_thread("chat-api", _THREAD, order="asc")
    # BOTH legs, one merged history — the api leg AND the channel-leg record.
    assert [item["message_id"] for item in read["items"]] == ["api-1", "chan-1"]
    assert read["total"] == 2
    # The transcript serves the person the thread aggregates.
    assert read["person_id"] == _PERSON_ID


async def test_another_grant_holder_reads_the_person_thread(fake, monkeypatch):
    # Grant-gated: a non-admin who is not the person still reads the aggregated thread, as the
    # caller-safe projection.
    fake.seed_route("chat-api")
    store = _store()
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    await create_record(
        store,
        _person_record(
            "api-1", "chat-api", door="api:conversations-messages", caller_principal="alice", created_at=10.0
        ),
    )
    _wire_manager(monkeypatch, _api_route("chat-api"))
    resolve_caller_as(monkeypatch, ResolvedCaller("bob", is_admin=False))
    read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert [item["message_id"] for item in read["items"]] == ["api-1"]
    assert "error" not in read["items"][0]


async def test_admin_reads_any_person_thread_on_a_valid_route(fake, monkeypatch):
    fake.seed_route("chat-api")
    store = _store()
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    await create_record(
        store,
        _person_record(
            "api-1", "chat-api", door="api:conversations-messages", caller_principal="alice", created_at=10.0
        ),
    )
    _wire_manager(monkeypatch, _api_route("chat-api"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert [item["message_id"] for item in read["items"]] == ["api-1"]


async def test_admin_unknown_route_keeps_its_own_404(fake, monkeypatch):
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    _wire_manager(monkeypatch, _api_route("chat-api"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(NotFoundError, match="route not found"):
        await ops.get_conversation_thread("nope", _THREAD)


async def test_a_route_the_person_never_wrote_under_is_404(fake, monkeypatch):
    # ``other`` is a valid route on the same target, but not one of the person's routes:
    # governs authz only, so it 404s the same as an unknown thread.
    fake.seed_route("chat-api")
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    _wire_manager(monkeypatch, _api_route("chat-api"), _api_route("other"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(NotFoundError, match="thread not found"):
        await ops.get_conversation_thread("other", _THREAD)


async def test_person_transcript_q_search_filters_the_merged_history(fake, monkeypatch):
    # ``q`` on the aggregated door runs the BOUNDED person search across every route index and
    # merges only the matching records; a filter that keeps a whole page reports truncated False.
    fake.seed_route("chat-api")
    fake.seed_route("line-b")
    store = _store()
    _seed_person(
        fake,
        _person(
            [
                _addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"]),
                _addr(door="channel:twilio", address="+2000", routes=["line-b"], our_identity="+15550009999"),
            ]
        ),
    )
    await create_record(
        store,
        _person_record(
            "m-widget-a", "chat-api", door="api:conversations-messages", caller_principal="alice", created_at=10.0
        ),
    )
    await create_record(
        store,
        _person_record(
            "m-plain-a", "chat-api", door="api:conversations-messages", caller_principal="alice", created_at=20.0
        ),
    )
    await create_record(store, _person_record("m-widget-b", "line-b", door="channel:twilio", created_at=30.0))
    _wire_manager(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))

    read = await ops.get_conversation_thread("chat-api", _THREAD, q="widget")

    # Only the two ``widget`` records, merged across both route indexes; the plain one is gone.
    assert [item["message_id"] for item in read["items"]] == ["m-widget-a", "m-widget-b"]
    assert read["total"] == 2
    assert read["truncated"] is False


async def test_person_transcript_q_search_reports_truncated_on_budget(fake, monkeypatch):
    # A route index that fills its per-index scan window may hold more, so the bounded person
    # search reports truncated LOUDLY rather than silently serving a partial filter.
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 2)
    fake.seed_route("chat-api")
    store = _store()
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    for index in range(3):
        await create_record(
            store,
            _person_record(
                f"m-widget-{index}",
                "chat-api",
                door="api:conversations-messages",
                caller_principal="alice",
                created_at=10.0 + index,
            ),
        )
    _wire_manager(monkeypatch, _api_route("chat-api"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))

    read = await ops.get_conversation_thread("chat-api", _THREAD, q="widget")

    assert read["truncated"] is True


async def test_a_target_mismatch_is_404(fake, monkeypatch):
    # The route resolves to a DIFFERENT target than the person is scoped to.
    other_target = ApiConversationRoute(
        owner="svc",
        route_name="chat-api",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="other-agent",
        runs_as="svc",
        callback_url="https://cb.example/x",
        runs_as_fingerprint="fp",
    )
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    _wire_manager(monkeypatch, other_target)
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(NotFoundError, match="thread not found"):
        await ops.get_conversation_thread("chat-api", _THREAD)


@pytest.mark.parametrize("q", [None, "anything"])
async def test_a_person_thread_naming_no_person_is_the_uniform_404(fake, monkeypatch, q):
    fake.seed_route("chat-api")
    _wire_manager(monkeypatch, _api_route("chat-api"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(NotFoundError, match="thread not found"):
        await ops.get_conversation_thread("chat-api", PERSON_THREAD_PREFIX, q=q)
