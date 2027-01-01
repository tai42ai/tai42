"""The LINKED person's AGGREGATED transcript door and its authorization.

A ``bridge:@person:{id}`` thread's records live in one per-route index PER ROUTE; the read is
a k-way merge across them, so one full created_at-ordered history is served (never a partial
leg), over the api-leg and the channel-leg records alike. The route's readers read it: the
supplied ``route_name`` is read through the one check, and the aggregate spans the person's
routes the caller reaches; a record of a route the caller owns is served whole, any other as
the caller projection. On an api-door route the principal one of the person's addresses on it
names reads it too: the records of that route's leg addressed to it, as the caller projection.
The supplied ``route_name`` must be one the thread is listed on; any other answers a reader the
one uniform not-found."""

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
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import record_query as record_query_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.session_replies import SESSION_REPLY_PRINCIPAL
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import PERSON_THREAD_PREFIX
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import NotFoundError

from .conftest import _store, create_record, serve_record_store_client
from .fake_record_redis import FakeRecordRedis
from .read_doors_harness import reading_as, serve_read_routes, the_route_owner_reading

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
    serve_record_store_client(monkeypatch, ctx)
    monkeypatch.setattr(persons_module, "client_ctx", ctx)
    return fk


def _seed_person(fake: FakeRecordRedis, person: Person) -> None:
    fake._strings[ConversationsSettings().keyspace.person_key(person.person_id)] = person.model_dump_json()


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


async def _seed_two_legs(fake, count: int, *, matching: set[int]) -> None:
    """``count`` records of the person, oldest first, on its two legs in turn; ``matching`` hold ``widget``."""
    fake.seed_route("line-a")
    fake.seed_route("line-b")
    legs = _addr(door="channel:twilio", address="+2000", routes=["line-a", "line-b"], our_identity="+15550009999")
    _seed_person(fake, _person([legs]))
    for index in range(count):
        record = _person_record(
            f"m{index}", ("line-a", "line-b")[index % 2], door="channel:twilio", created_at=10.0 + index
        )
        text = "widget" if index in matching else "other"
        await create_record(_store(), record.model_copy(update={"inbound_text": text}))


@pytest.mark.parametrize(
    ("newest_first", "found", "examined"),
    [(False, [[], [], ["m4"]], [2, 2, 1]), (True, [["m4"], [], []], [2, 2, 1])],
)
async def test_an_aggregated_search_reaches_every_candidate_a_budget_at_a_time(
    fake, monkeypatch, newest_first, found, examined
):
    monkeypatch.setattr(record_query_module, "_FILTER_RECORD_SCAN", 2)
    monkeypatch.setattr(record_query_module, "_FILTER_SCAN_WINDOW", 1)
    await _seed_two_legs(fake, 5, matching={4})

    pages, after = [], None
    while not pages or after is not None:
        page, _ = await _store().list_person_thread_records(
            ["line-a", "line-b"], _THREAD, limit=10, after=after, newest_first=newest_first, q="widget"
        )
        pages.append(page)
        after = page.next

    assert [[r.message_id for r in page.records] for page in pages] == found
    assert [page.examined for page in pages] == examined
    assert [page.truncated for page in pages] == [True, True, False]


async def test_an_aggregated_search_page_that_fills_stops_there(fake):
    await _seed_two_legs(fake, 4, matching={0, 1, 3})

    first, _ = await _store().list_person_thread_records(["line-a", "line-b"], _THREAD, limit=2, q="widget")
    second, _ = await _store().list_person_thread_records(
        ["line-a", "line-b"], _THREAD, limit=2, after=first.next, q="widget"
    )

    assert [r.message_id for r in first.records] == ["m0", "m1"]
    assert (first.examined, first.total, first.truncated) == (2, 2, False)
    assert [r.message_id for r in second.records] == ["m3"]
    assert (second.examined, second.next) == (2, None)


async def test_an_aggregated_read_keeps_the_records_its_predicate_admits_past_the_cut(fake):
    await _seed_two_legs(fake, 5, matching=set())

    pages, after = [], None
    while not pages or after is not None:
        page, _ = await _store().list_person_thread_records(
            ["line-a", "line-b"],
            _THREAD,
            limit=1,
            after=after,
            keep=lambda record: record.message_id in {"m1", "m4"},
        )
        pages.append(page)
        after = page.next

    assert [[r.message_id for r in page.records] for page in pages] == [["m1"], ["m4"], []]
    assert [(page.total, page.examined, page.truncated) for page in pages] == [
        (1, 2, False),
        (1, 3, False),
        (0, 0, False),
    ]


async def test_an_aggregated_read_by_predicate_reports_truncated_on_budget(fake, monkeypatch):
    monkeypatch.setattr(record_query_module, "_FILTER_RECORD_SCAN", 2)
    await _seed_two_legs(fake, 3, matching=set())

    first, _ = await _store().list_person_thread_records(
        ["line-a", "line-b"], _THREAD, limit=10, keep=lambda record: record.message_id == "m2"
    )
    second, _ = await _store().list_person_thread_records(
        ["line-a", "line-b"], _THREAD, limit=10, after=first.next, keep=lambda record: record.message_id == "m2"
    )

    assert (first.records, first.total, first.truncated) == ([], 0, True)
    assert [r.message_id for r in second.records] == ["m2"]
    assert (second.truncated, second.next) == (False, None)


async def test_an_aggregated_search_by_predicate_keeps_the_records_both_admit(fake):
    await _seed_two_legs(fake, 4, matching={0, 1})

    page, _ = await _store().list_person_thread_records(
        ["line-a", "line-b"], _THREAD, limit=10, q="widget", keep=lambda record: record.route_name == "line-b"
    )

    assert [r.message_id for r in page.records] == ["m1"]
    assert (page.total, page.examined) == (1, 4)


# -- the transcript door: authz + both directions ----------------------------


def _shared_with_alice(route: ConversationRoute) -> ConversationRoute:
    return route.model_copy(update={"visibility": "shared", "shared_with": ["alice"]})


async def _seed_both_legs(fake) -> None:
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


@pytest.mark.parametrize("is_admin", [False, True])
async def test_the_routes_owner_reads_both_legs_whole(fake, monkeypatch, is_admin):
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    with reading_as(monkeypatch, "svc", is_admin=is_admin):
        read = await ops.get_conversation_thread("chat-api", _THREAD, order="asc")
    # BOTH legs, one merged history — the api leg AND the channel-leg record.
    assert [item["message_id"] for item in read["items"]] == ["api-1", "chan-1"]
    assert read["total"] == 2
    assert all("error" in item for item in read["items"])
    # The transcript serves the person the thread aggregates.
    assert read["person_id"] == _PERSON_ID


async def test_a_sharee_reads_the_legs_of_the_routes_it_reaches_as_the_caller_projection(fake, monkeypatch):
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _shared_with_alice(_api_route("chat-api")), _channel_route("line-b"))
    with reading_as(monkeypatch, "alice"):
        read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert [item["message_id"] for item in read["items"]] == ["api-1"]
    assert "error" not in read["items"][0]


@pytest.mark.parametrize(
    ("principal", "is_admin", "route_name"),
    [("bob", False, "chat-api"), ("root", True, "chat-api"), ("alice", False, "line-b")],
)
async def test_a_caller_outside_the_named_route_is_out_of_reach(fake, monkeypatch, principal, is_admin, route_name):
    # ``alice`` reaches ``chat-api`` alone: an address opens the thread under the api route it is
    # on, never under another. The others hold no address of the person.
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _shared_with_alice(_api_route("chat-api")), _channel_route("line-b"))
    with (
        reading_as(monkeypatch, principal, is_admin=is_admin),
        pytest.raises(RecordOutOfReachError, match=rf"^route {route_name} is not yours or does not exist$"),
    ):
        await ops.get_conversation_thread(route_name, _THREAD)


def _channel_leg() -> PersonAddress:
    return _addr(door="channel:twilio", address="+2000", routes=["line-b"], our_identity="+15550009999")


def _api_leg(address: str) -> PersonAddress:
    return _addr(door="api:conversations-messages", address=address, routes=["chat-api"])


async def _seed_two_programs(fake) -> None:
    """Both legs, the api one holding alice's message and carol's, each answered by a session reply."""
    await _seed_both_legs(fake)
    _seed_person(fake, _person([_api_leg("alice/u7"), _channel_leg(), _api_leg("carol/u9")]))
    message = _person_record("api-2", "chat-api", door="api:conversations-messages", created_at=11.0)
    await create_record(
        _store(), message.model_copy(update={"client_address": "carol/u9", "caller_principal": "carol"})
    )
    for reply_id, address, answered, created_at in (
        ("reply-2", "carol/u9", "api-2", 12.0),
        ("reply-1", "alice/u7", "api-1", 13.0),
    ):
        reply = _person_record(reply_id, "chat-api", door="api:conversations-messages", created_at=created_at)
        sent = {
            "client_address": address,
            "caller_principal": SESSION_REPLY_PRINCIPAL,
            "origin": "operator",
            "inbound_text": "",
            "turn_message_id": answered,
        }
        await create_record(_store(), reply.model_copy(update=sent))


def _message_ids(read: dict) -> list[str]:
    return [item["message_id"] for item in read["items"]]


async def test_the_principal_an_address_names_reads_its_messages_and_the_replies_to_them(fake, monkeypatch):
    await _seed_two_programs(fake)
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    with reading_as(monkeypatch, "alice"):
        read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert _message_ids(read) == ["api-1", "reply-1"]
    assert read["items"][1]["answer"] == "answer reply-1"
    assert all("error" not in item for item in read["items"])
    # Its own records alone are counted; the other program's two are passed over.
    assert (read["total"], read["examined"]) == (2, 2)
    assert (read["truncated"], read["next_cursor"]) == (False, None)
    assert read["person_id"] == _PERSON_ID
    assert read["person_addresses"] == []


async def test_the_read_of_the_principal_an_address_names_is_a_filtered_page(fake, monkeypatch):
    await _seed_two_programs(fake)
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    with reading_as(monkeypatch, "alice"):
        newest = await ops.get_conversation_thread("chat-api", _THREAD, order="desc")
        unmatched = await ops.get_conversation_thread("chat-api", _THREAD, q="nothing holds this")
        first = await ops.get_conversation_thread("chat-api", _THREAD, page_size=1)
        second = await ops.get_conversation_thread("chat-api", _THREAD, page_size=1, cursor=first["next_cursor"])
    assert _message_ids(newest) == ["reply-1", "api-1"]
    assert (unmatched["items"], unmatched["total"], unmatched["examined"]) == ([], 0, 0)
    assert _message_ids(first) == ["api-1"]
    assert _message_ids(second) == ["reply-1"]


async def test_a_principal_no_address_of_the_person_names_is_out_of_reach(fake, monkeypatch):
    # The unlink took alice's address off the person; the other id names no person at all.
    await _seed_both_legs(fake)
    _seed_person(fake, _person([_channel_leg()]))
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    for thread_id in (_THREAD, f"{PERSON_THREAD_PREFIX}nobody"):
        with (
            reading_as(monkeypatch, "alice"),
            pytest.raises(RecordOutOfReachError, match=r"^route chat-api is not yours or does not exist$"),
        ):
            await ops.get_conversation_thread("chat-api", thread_id)


async def test_a_sharee_of_a_disabled_route_reads_only_by_an_address_of_the_person(fake, monkeypatch):
    await _seed_both_legs(fake)
    disabled = _api_route("chat-api").model_copy(
        update={"visibility": "shared", "shared_with": ["alice", "bob"], "enabled": False}
    )
    serve_read_routes(monkeypatch, disabled, _channel_route("line-b"))
    with reading_as(monkeypatch, "bob"), pytest.raises(RecordDisabledError, match=r"^route chat-api is disabled$"):
        await ops.get_conversation_thread("chat-api", _THREAD)
    with reading_as(monkeypatch, "alice"):
        assert _message_ids(await ops.get_conversation_thread("chat-api", _THREAD)) == ["api-1"]


async def test_the_principal_an_address_names_reads_on_after_a_link_absorbed_the_person(fake, monkeypatch):
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    survivor = _person([_channel_leg(), _api_leg("alice/u7")])
    _seed_person(fake, survivor.model_copy(update={"person_id": "P0"}))
    fake._strings.pop(ConversationsSettings().keyspace.person_key(_PERSON_ID))
    fake.seed_absorbed(_PERSON_ID, "P0")

    with reading_as(monkeypatch, "alice"):
        absorbed = await ops.get_conversation_thread("chat-api", _THREAD)
        surviving = await ops.get_conversation_thread("chat-api", f"{PERSON_THREAD_PREFIX}P0")

    assert _message_ids(absorbed) == ["api-1"]
    assert absorbed["person_id"] == "P0"
    # The thread its next message goes to, holding nothing of it yet: an empty page, no 404.
    assert (surviving["items"], surviving["total"], surviving["person_id"]) == ([], 0, "P0")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_an_unknown_route_is_out_of_reach(fake, monkeypatch):
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    serve_read_routes(monkeypatch, _api_route("chat-api"))
    with pytest.raises(RecordOutOfReachError, match=r"^route nope is not yours or does not exist$"):
        await ops.get_conversation_thread("nope", _THREAD)


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_route_the_person_never_wrote_under_is_404(fake, monkeypatch):
    # ``other`` is a valid route on the same target, but not one of the person's routes:
    # governs authz only, so it 404s the same as an unknown thread.
    fake.seed_route("chat-api")
    _seed_person(fake, _person([_addr(door="api:conversations-messages", address="alice/u7", routes=["chat-api"])]))
    serve_read_routes(monkeypatch, _api_route("chat-api"), _api_route("other"))
    with pytest.raises(NotFoundError, match="thread not found"):
        await ops.get_conversation_thread("other", _THREAD)


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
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
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))

    read = await ops.get_conversation_thread("chat-api", _THREAD, q="widget")

    # Only the two ``widget`` records, merged across both route indexes; the plain one is gone.
    assert [item["message_id"] for item in read["items"]] == ["m-widget-a", "m-widget-b"]
    assert read["total"] == 2
    assert read["truncated"] is False


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_person_transcript_q_search_reports_truncated_on_budget(fake, monkeypatch):
    # A route index that fills its per-index scan window may hold more, so the bounded person
    # search reports truncated LOUDLY rather than silently serving a partial filter.
    monkeypatch.setattr(record_query_module, "_FILTER_RECORD_SCAN", 2)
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
    serve_read_routes(monkeypatch, _api_route("chat-api"))

    read = await ops.get_conversation_thread("chat-api", _THREAD, q="widget")

    assert read["truncated"] is True


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_listed_thread_opens_on_a_route_given_another_target_since(fake, monkeypatch):
    await _seed_both_legs(fake)
    retargeted = _api_route("chat-api").model_copy(update={"target_name": "other-agent"})
    serve_read_routes(monkeypatch, retargeted, _channel_route("line-b"))
    read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert [item["message_id"] for item in read["items"]] == ["api-1", "chan-1"]


def _headed(read: dict) -> list[tuple[str, list[str]]]:
    return [(address["address"], address["routes"]) for address in read["person_addresses"]]


async def test_a_listed_thread_opens_after_an_unlink_took_its_route_off_the_person(fake, monkeypatch):
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _shared_with_alice(_api_route("chat-api")), _channel_route("line-b"))
    kept = _addr(door="channel:twilio", address="+2000", routes=["line-b"], our_identity="+15550009999")
    _seed_person(fake, _person([kept]))

    with reading_as(monkeypatch, "svc"):
        read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert [item["message_id"] for item in read["items"]] == ["api-1", "chan-1"]
    assert _headed(read) == [("+2000", ["line-b"])]

    # A reader of the left route alone reads its leg, and no address the person holds elsewhere.
    with reading_as(monkeypatch, "alice"):
        read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert [item["message_id"] for item in read["items"]] == ["api-1"]
    assert _headed(read) == []


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_listed_thread_opens_after_a_link_absorbed_its_person(fake, monkeypatch):
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _api_route("chat-api"), _channel_route("line-b"))
    survivor = _person([_addr(door="channel:twilio", address="+3000", routes=["line-b"], our_identity="+15550009999")])
    _seed_person(fake, survivor.model_copy(update={"person_id": "P0"}))
    fake._strings.pop(ConversationsSettings().keyspace.person_key(_PERSON_ID))
    fake.seed_absorbed(_PERSON_ID, "P0")

    read = await ops.get_conversation_thread("chat-api", _THREAD)

    # The thread's own stored messages, headed by who the person is now.
    assert [item["message_id"] for item in read["items"]] == ["api-1", "chan-1"]
    assert read["person_id"] == "P0"
    assert _headed(read) == [("+3000", ["line-b"])]


async def test_a_person_thread_is_headed_by_the_addresses_on_the_routes_the_caller_reads(fake, monkeypatch):
    await _seed_both_legs(fake)
    serve_read_routes(monkeypatch, _shared_with_alice(_api_route("chat-api")), _channel_route("line-b"))
    with reading_as(monkeypatch, "svc"):
        read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert _headed(read) == [("alice/u7", ["chat-api"]), ("+2000", ["line-b"])]
    with reading_as(monkeypatch, "alice"):
        read = await ops.get_conversation_thread("chat-api", _THREAD)
    assert _headed(read) == [("alice/u7", ["chat-api"])]


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
@pytest.mark.parametrize("q", [None, "anything"])
async def test_a_person_thread_naming_no_person_is_the_uniform_404(fake, monkeypatch, q):
    fake.seed_route("chat-api")
    serve_read_routes(monkeypatch, _api_route("chat-api"))
    with pytest.raises(NotFoundError, match="thread not found"):
        await ops.get_conversation_thread("chat-api", PERSON_THREAD_PREFIX, q=q)
