"""The operator read doors: one answer record by id, a thread's transcript and the route's
thread listing.

Each is the route's readers', decided by the one check as the route's own read is: its owner,
and its sharees while it is enabled. On an api-door route the record and the transcript have
one more reader: the principal the record's address names at the poll; at the transcript, the
principal a route-keyed thread's address names and, on a linked person's thread, the one an
address of the person on the route names. The route's owner reads the whole record, every other
reader the caller projection. Each deny asserts the SPECIFIC typed error.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest
from tai42_contract.conversations import AnswerPart, Person
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK, masked_part
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

from .conftest import create_record, person_address
from .read_doors_harness import (
    API_READ_ROUTE,
    answer_record,
    reading_as,
    routed_record_redis,
    routed_record_store,
    serve_read_route_as_api,
    serve_read_route_with,
    serve_read_routes,
    the_route_owner_reading,
)

pytestmark = pytest.mark.usefixtures(routed_record_redis.__name__, routed_record_store.__name__)


# -- get_conversation_message and get_conversation_thread: their two readers ---

_ADDRESS = "alice/user-7"
_THREAD = f"bridge:chat:{_ADDRESS}"
#: A person thread: a linked participant's later records key it, whichever route they ride.
_PERSON_ID = "0b6c2a52-6f3e-4a8e-9d55-2f4f8e7c1a90"
_PERSON_THREAD = person_thread_id(_PERSON_ID)

#: The internal detail of a turn that ran as the ROUTE's runs_as key, plus the delivery
#: machine's own bookkeeping: the whole record carries it, the caller projection withholds it.
_INTERNAL_FIELDS = ("error", "attempts", "sends", "callback_url", "door", "our_identity")

_DENIAL = "turn denied: access denied: POST /api/agents/foo/runs is not permitted for 'metrics-svc'"

#: The one check's refusal of a route out of the caller's reach, the same text the route's own read gives.
_CHAT_OUT_OF_REACH = r"^route chat is not yours or does not exist$"


async def _seed_failed_turn(routed_record_store, *, door: str = "api:conversations-messages") -> None:
    await create_record(
        routed_record_store,
        answer_record(
            "m1",
            door=door,
            caller_principal="alice" if door.startswith("api:") else None,
            status=DeliveryStatus.FAILED,
            error=_DENIAL,
            thread_id=_THREAD,
            client_address=_ADDRESS,
        ),
    )


async def _read_both(route_name: str = "chat") -> list[dict]:
    """The record ``m1`` as the poll serves it and as the thread's transcript serves it."""
    record = await ops.get_conversation_message(route_name, "m1")
    (item,) = (await ops.get_conversation_thread(route_name, _THREAD))["items"]
    return [record, item]


@pytest.mark.parametrize("is_admin", [False, True])
async def test_the_route_owner_reads_the_whole_record_with_its_cause(routed_record_store, monkeypatch, is_admin):
    await _seed_failed_turn(routed_record_store)
    with reading_as(monkeypatch, "svc", is_admin=is_admin):
        views = await _read_both()
    for view in views:
        assert view["error"] == _DENIAL
        for field in _INTERNAL_FIELDS:
            assert field in view


async def test_a_sharee_reads_the_caller_projection(routed_record_store, monkeypatch):
    await _seed_failed_turn(routed_record_store)
    serve_read_route_with(monkeypatch, visibility="shared", shared_with=["bob"])
    with reading_as(monkeypatch, "bob"):
        views = await _read_both()
    for view in views:
        assert view["message_id"] == "m1"
        assert view["answer"] == "the answer"
        assert view["delivery_status"] == "failed"
        assert view["inbound_text"] == "ask m1"
        for field in _INTERNAL_FIELDS:
            assert field not in view
        assert "metrics-svc" not in repr(view)


@pytest.mark.parametrize(("principal", "is_admin"), [("carol", False), ("root", True)])
async def test_a_caller_who_neither_owns_nor_is_shared_the_route_is_out_of_reach(
    routed_record_store, monkeypatch, principal, is_admin
):
    await _seed_failed_turn(routed_record_store)
    with reading_as(monkeypatch, principal, is_admin=is_admin):
        with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
            await ops.get_conversation_message("chat", "m1")
        with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
            await ops.get_conversation_thread("chat", _THREAD)


async def test_a_caller_out_of_reach_learns_nothing_of_a_message_id(routed_record_store, monkeypatch):
    # A stored id and an id nothing holds meet the one refusal, so no id is confirmed to exist.
    await _seed_failed_turn(routed_record_store)
    with reading_as(monkeypatch, "carol"):
        for message_id in ("m1", "missing"):
            with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
                await ops.get_conversation_message("chat", message_id)


async def test_a_sharee_of_a_disabled_route_is_refused_and_its_owner_reads(routed_record_store, monkeypatch):
    await _seed_failed_turn(routed_record_store)
    serve_read_route_with(monkeypatch, visibility="shared", shared_with=["bob"], enabled=False)
    with reading_as(monkeypatch, "bob"):
        with pytest.raises(RecordDisabledError, match=r"^route chat is disabled$"):
            await ops.get_conversation_message("chat", "m1")
        with pytest.raises(RecordDisabledError, match=r"^route chat is disabled$"):
            await ops.get_conversation_thread("chat", _THREAD)
    with reading_as(monkeypatch, "svc"):
        assert all(view["error"] == _DENIAL for view in await _read_both())


async def test_the_api_threads_principal_reads_its_own_thread_as_the_caller_projection(
    routed_record_store, monkeypatch
):
    # The api door names its thread by the posting principal; that principal reads what it
    # posted and was answered, neither owning nor shared the route.
    serve_read_route_as_api(monkeypatch)
    await _seed_failed_turn(routed_record_store)
    with reading_as(monkeypatch, "alice"):
        views = await _read_both()
    for view in views:
        assert view["message_id"] == "m1"
        assert view["caller_principal"] == "alice"
        assert "error" not in view


async def test_another_principal_reads_no_api_thread_of_the_route(routed_record_store, monkeypatch):
    serve_read_route_as_api(monkeypatch)
    await _seed_failed_turn(routed_record_store)
    with reading_as(monkeypatch, "bob"):
        with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
            await ops.get_conversation_message("chat", "m1")
        with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
            await ops.get_conversation_thread("chat", _THREAD)


async def _seed_person_thread_record(
    routed_record_redis, routed_record_store, *, operator: str | None = None, **update: object
) -> None:
    """``m2`` on the api route, keyed to the person alice's api address joined, addressed to it.

    An ``operator`` record when ``operator`` names its sender; alice's own client record otherwise.
    """
    person = Person(
        person_id=_PERSON_ID,
        target_kind="agent",
        target_name="assistant",
        created_at=datetime.now(UTC),
        addresses=[person_address(_ADDRESS, door="api:conversations-messages", routes=("chat",))],
    )
    routed_record_redis._strings[ConversationsSettings().keyspace.person_key(_PERSON_ID)] = person.model_dump_json()
    record = answer_record(
        "m2",
        door="api:conversations-messages",
        caller_principal=operator or "alice",
        status=DeliveryStatus.DELIVERED,
        error=_DENIAL,
        thread_id=_PERSON_THREAD,
        client_address=_ADDRESS,
    )
    if operator is not None:
        record = ConversationRecord.model_validate(
            record.model_dump() | {"origin": "operator", "operator_send": True, "inbound_text": ""}
        )
    await create_record(routed_record_store, record.model_copy(update=update))


async def test_the_principal_the_records_address_names_polls_it_on_a_person_thread(
    routed_record_redis, routed_record_store, monkeypatch
):
    # A person join keys the participant's later records to the person thread; their address
    # still names the posting principal, who polls them as the caller projection.
    serve_read_route_as_api(monkeypatch)
    await _seed_person_thread_record(routed_record_redis, routed_record_store)
    with reading_as(monkeypatch, "alice"):
        view = await ops.get_conversation_message("chat", "m2")
    assert view["message_id"] == "m2"
    assert view["thread_id"] == _PERSON_THREAD
    assert view["answer"] == "the answer"
    assert "error" not in view


_CODE = "LINK-ABCDEFGH"
_MASKED_REPLY = [masked_part(AnswerPart(message=f"Send {_CODE} from your other chat."))]


async def _seed_masked_reply(routed_record_redis, routed_record_store) -> None:
    """``m2`` as :func:`_seed_person_thread_record` writes it, answered with a pairing code its record masks."""
    await _seed_person_thread_record(
        routed_record_redis, routed_record_store, answer=_MASKED_REPLY[0].message, answer_parts=_MASKED_REPLY
    )


async def test_the_principal_the_records_address_names_polls_a_masked_code_as_it_is_delivered(
    routed_record_redis, routed_record_store, monkeypatch
):
    serve_read_route_as_api(monkeypatch)
    await _seed_masked_reply(routed_record_redis, routed_record_store)
    with reading_as(monkeypatch, "alice"):
        view = await ops.get_conversation_message("chat", "m2")
    assert view["answer"] == f"Send {_CODE} from your other chat."
    # One plain text is the whole answer, as an unmasked one is served.
    assert view["answer_parts"] is None
    assert "error" not in view


async def test_every_other_read_serves_a_masked_code_masked(routed_record_redis, routed_record_store, monkeypatch):
    serve_read_routes(monkeypatch, API_READ_ROUTE.model_copy(update={"visibility": "shared", "shared_with": ["alice"]}))
    monkeypatch.setattr(persons_module, "client_ctx", client_ctx_yielding(routed_record_redis))
    await _seed_masked_reply(routed_record_redis, routed_record_store)
    with reading_as(monkeypatch, "svc"):
        reads = [await ops.get_conversation_message("chat", "m2")]
    # The address's own principal reads it masked too, wherever it is not the delivery.
    with reading_as(monkeypatch, "alice"):
        reads += (await ops.get_conversation_thread("chat", _PERSON_THREAD))["items"]
        reads += (await ops.search_conversation_messages("chat", q="other chat"))["items"]
        assert (await ops.search_conversation_messages("chat", q=_CODE))["items"] == []
    assert [read["message_id"] for read in reads] == ["m2"] * 3
    for read in reads:
        assert read["answer"] == f"Send {PAIR_CODE_MASK} from your other chat."
        assert _CODE not in str(read)
        assert "delivery_text" not in str(read)


async def test_an_operator_record_addressed_to_the_principal_is_polled_by_it(
    routed_record_redis, routed_record_store, monkeypatch
):
    # An operator record names its sender in ``caller_principal``; the address names whom it answers.
    serve_read_route_as_api(monkeypatch)
    await _seed_person_thread_record(routed_record_redis, routed_record_store, operator="op-1")
    with reading_as(monkeypatch, "alice"):
        view = await ops.get_conversation_message("chat", "m2")
    assert view["caller_principal"] == "op-1"
    assert "error" not in view


async def test_another_principal_polls_no_record_addressed_to_the_principal(
    routed_record_redis, routed_record_store, monkeypatch
):
    serve_read_route_as_api(monkeypatch)
    await _seed_person_thread_record(routed_record_redis, routed_record_store)
    with reading_as(monkeypatch, "bob"), pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
        await ops.get_conversation_message("chat", "m2")


async def test_a_channel_thread_is_read_by_the_routes_readers_alone(routed_record_store, monkeypatch):
    # A channel door's address names no principal, even one spelled like an api address.
    await _seed_failed_turn(routed_record_store, door="channel:twilio")
    with reading_as(monkeypatch, "alice"):
        with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
            await ops.get_conversation_message("chat", "m1")
        with pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
            await ops.get_conversation_thread("chat", _THREAD)


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_an_unknown_or_cross_route_record_is_404(routed_record_store):
    await _seed_failed_turn(routed_record_store)
    with pytest.raises(NotFoundError, match="conversation record not found"):
        await ops.get_conversation_message("chat", "missing")
    # A record of a route no routing row names is out of everyone's reach.
    with pytest.raises(RecordOutOfReachError, match=r"^route other-route is not yours or does not exist$"):
        await ops.get_conversation_message("other-route", "m1")


# -- list_conversation_threads: the route's readers ---------------------------


async def _seed_listed_thread(routed_record_store) -> None:
    await create_record(
        routed_record_store,
        answer_record(
            "m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED
        ),
    )


async def test_the_route_owner_reads_the_thread_listing(routed_record_store, monkeypatch):
    await _seed_listed_thread(routed_record_store)
    with reading_as(monkeypatch, "svc"):
        listed = await ops.list_conversation_threads("chat")
    assert [item["thread_id"] for item in listed["items"]] == ["bridge:chat:m1"]


async def test_an_administrator_who_neither_owns_nor_is_shared_the_route_is_out_of_reach(
    routed_record_store, monkeypatch
):
    await _seed_listed_thread(routed_record_store)
    with reading_as(monkeypatch, "root", is_admin=True), pytest.raises(RecordOutOfReachError, match=_CHAT_OUT_OF_REACH):
        await ops.list_conversation_threads("chat")


async def test_a_sharee_reads_the_thread_listing_of_an_enabled_shared_route(routed_record_store, monkeypatch):
    await _seed_listed_thread(routed_record_store)
    serve_read_route_with(monkeypatch, visibility="shared", shared_with=["bob"])
    with reading_as(monkeypatch, "bob"):
        listed = await ops.list_conversation_threads("chat")
    assert [item["thread_id"] for item in listed["items"]] == ["bridge:chat:m1"]


async def test_a_disabled_routes_listing_reads_for_its_owner_and_refuses_its_sharee(routed_record_store, monkeypatch):
    await _seed_listed_thread(routed_record_store)
    serve_read_route_with(monkeypatch, visibility="shared", shared_with=["bob"], enabled=False)
    with reading_as(monkeypatch, "svc"):
        assert (await ops.list_conversation_threads("chat"))["total"] == 1
    with reading_as(monkeypatch, "bob"), pytest.raises(RecordDisabledError, match=r"^route chat is disabled$"):
        await ops.list_conversation_threads("chat")


@pytest.mark.parametrize(("principal", "is_admin"), [("svc", False), ("root", True), ("alice", False)])
async def test_an_unknown_route_is_the_same_404_to_everyone(routed_record_store, monkeypatch, principal, is_admin):
    with (
        reading_as(monkeypatch, principal, is_admin=is_admin),
        pytest.raises(RecordOutOfReachError, match=r"^route other-route is not yours or does not exist$"),
    ):
        await ops.list_conversation_threads("other-route")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_thread_listing_summarizes_and_pages(routed_record_store):
    now = time.time()
    for index in range(3):
        await create_record(
            routed_record_store,
            answer_record(
                f"m{index}",
                door="channel:twilio",
                caller_principal=None,
                status=DeliveryStatus.DELIVERED,
                thread_id=f"bridge:chat:+1555000{index}",
                created_at=now + index,
            ),
        )

    first = await ops.list_conversation_threads("chat", page_size=2)
    assert first["total"] == 3
    assert first["next_cursor"] is not None
    assert [item["thread_id"] for item in first["items"]] == ["bridge:chat:+15550002", "bridge:chat:+15550001"]
    assert first["items"][0]["message_count"] == 1
    assert first["items"][0]["last_delivery_status"] == "delivered"
    assert first["items"][0]["client_address"] == "user-7"

    last = await ops.list_conversation_threads("chat", cursor=first["next_cursor"], page_size=2)
    assert [item["thread_id"] for item in last["items"]] == ["bridge:chat:+15550000"]
    assert last["next_cursor"] is None


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_thread_listing_refuses_a_bad_page_size_and_a_malformed_cursor(routed_record_store):
    with pytest.raises(BadRequestError, match="must be >= 1"):
        await ops.list_conversation_threads("chat", page_size=0)
    with pytest.raises(BadRequestError, match="'cursor' is malformed"):
        await ops.list_conversation_threads("chat", cursor="not-a-cursor")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_page_size_above_the_cap_is_capped_not_refused(routed_record_store):
    listed = await ops.list_conversation_threads("chat", page_size=10_000)
    assert listed["page_size"] == ops.MAX_THREAD_PAGE_SIZE


# -- get_conversation_thread: the transcript's paging -------------------------


async def _seed_thread(routed_record_store) -> None:
    now = time.time()
    for index in range(2):
        await create_record(
            routed_record_store,
            answer_record(
                f"t{index}",
                door="channel:twilio",
                caller_principal=None,
                status=DeliveryStatus.DELIVERED,
                thread_id=_THREAD,
                created_at=now + index,
            ),
        )


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_thread_reads_oldest_first(routed_record_store):
    await _seed_thread(routed_record_store)

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert [item["message_id"] for item in read["items"]] == ["t0", "t1"]
    assert read["total"] == 2
    assert read["next_cursor"] is None
    assert read["order"] == "asc"
    # A route-keyed thread aggregates no linked person.
    assert read["person_id"] is None
    assert read["person_addresses"] is None
    assert read["items"][0]["inbound_text"] == "ask t0"
    assert read["unreadable"] == 0


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_transcript_counts_an_unreadable_member(routed_record_redis, routed_record_store):
    # A thread whose member row is gone is skipped and COUNTED on the envelope's
    # ``unreadable``, never a silently shorter transcript.
    await _seed_thread(routed_record_store)
    routed_record_redis._hashes.pop(ConversationsSettings().keyspace.record_key("t0"))

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert [item["message_id"] for item in read["items"]] == ["t1"]
    assert read["unreadable"] == 1


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_reading_past_the_end_gets_an_empty_page_not_a_refusal(routed_record_store):
    # A cursor past the end of a thread that reads is valid data, never a 404.
    await _seed_thread(routed_record_store)

    whole = await ops.get_conversation_thread("chat", _THREAD, page_size=1)
    last = await ops.get_conversation_thread("chat", _THREAD, cursor=whole["next_cursor"], page_size=1)
    past = SortedSetPosition(score=4_000_000_000.0, member="zz").to_token()
    read = await ops.get_conversation_thread("chat", _THREAD, cursor=past, page_size=1)

    assert last["next_cursor"] is None
    assert read["items"] == []
    assert read["total"] == 2
    assert read["next_cursor"] is None


async def test_an_unknown_thread_is_404_and_an_unknown_route_out_of_reach(routed_record_store, monkeypatch):
    # A thread the route's index does not hold — never seen, or every record expired — is a
    # 404 to the route's reader; a route no row names is the one check's 404 to everyone.
    await _seed_thread(routed_record_store)
    with reading_as(monkeypatch, "svc"), pytest.raises(NotFoundError, match="conversation thread not found"):
        await ops.get_conversation_thread("chat", "bridge:chat:nobody")
    for principal, is_admin in (("svc", False), ("root", True)):
        with (
            reading_as(monkeypatch, principal, is_admin=is_admin),
            pytest.raises(RecordOutOfReachError, match=r"^route other-route is not yours or does not exist$"),
        ):
            await ops.get_conversation_thread("other-route", _THREAD)


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_the_transcript_pages(routed_record_store):
    await _seed_thread(routed_record_store)

    first = await ops.get_conversation_thread("chat", _THREAD, page_size=1)
    second = await ops.get_conversation_thread("chat", _THREAD, cursor=first["next_cursor"], page_size=1)

    assert [item["message_id"] for item in first["items"]] == ["t0"]
    assert first["next_cursor"] is not None
    assert [item["message_id"] for item in second["items"]] == ["t1"]
    assert second["next_cursor"] is None


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_the_transcript_tails_newest_first_on_request(routed_record_store):
    # The live-tail order a 5s monitor poll needs: page 1 is always the latest messages,
    # so a thread past one page still shows what just arrived.
    await _seed_thread(routed_record_store)

    first = await ops.get_conversation_thread("chat", _THREAD, page_size=1, order="desc")
    second = await ops.get_conversation_thread("chat", _THREAD, cursor=first["next_cursor"], page_size=1, order="desc")

    assert [item["message_id"] for item in first["items"]] == ["t1"]
    assert first["order"] == "desc"
    assert first["next_cursor"] is not None
    assert [item["message_id"] for item in second["items"]] == ["t0"]
    assert second["next_cursor"] is None


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_the_transcript_refuses_an_unknown_order(routed_record_store):
    await _seed_thread(routed_record_store)
    with pytest.raises(BadRequestError, match="order must be one of"):
        await ops.get_conversation_thread("chat", _THREAD, order="newest")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_the_transcript_refuses_a_blank_thread_id(routed_record_store):
    # A blank id builds a well-formed key every other blank builds; the store raises a bare
    # ValueError on it, which would surface as an unmapped 500.
    for blank in ("", "   "):
        with pytest.raises(BadRequestError, match="thread_id must be a non-blank"):
            await ops.get_conversation_thread("chat", blank)


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_the_transcript_refuses_a_malformed_cursor_and_a_bad_page_size(routed_record_store):
    await _seed_thread(routed_record_store)
    with pytest.raises(BadRequestError, match="'cursor' is malformed"):
        await ops.get_conversation_thread("chat", _THREAD, cursor="not-a-cursor")
    with pytest.raises(BadRequestError, match="must be >= 1"):
        await ops.get_conversation_thread("chat", _THREAD, page_size=0)
