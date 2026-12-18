"""The operator read doors: one answer record by id, a thread's transcript, the route's
thread listing, and the admin-tier failed-delivery listing.

The record and transcript reads are grant-gated: any authenticated grant-holder reads
them, an admin getting the whole record and a non-admin the caller-safe projection. The
route's thread listing is its readers', decided by the one check as the route's own read
is. The failed-delivery listing is admin-only. Each deny asserts the SPECIFIC typed error.
"""

from __future__ import annotations

import time

import pytest
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, ForbiddenError, NotFoundError
from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

from .conftest import ResolvedCaller, create_record, resolve_caller_as
from .read_doors_harness import (
    reading_as,
    routed_record_redis,
    routed_record_store,
    serve_read_route_as_api,
    serve_read_route_with,
    the_route_owner_reading,
)

pytestmark = pytest.mark.usefixtures(routed_record_redis.__name__, routed_record_store.__name__)


def _record(
    message_id: str,
    *,
    door: str,
    caller_principal: str | None,
    status: DeliveryStatus,
    error: str | None = None,
    thread_id: str | None = None,
    created_at: float | None = None,
) -> ConversationRecord:
    now = created_at if created_at is not None else time.time()
    return ConversationRecord(
        error=error,
        message_id=message_id,
        route_name="chat",
        door=door,  # type: ignore[arg-type]
        thread_id=thread_id or f"bridge:chat:{message_id}",
        client_address="user-7",
        inbound_text=f"ask {message_id}",
        our_identity="+15550001111" if door.startswith("channel:") else None,
        callback_url="https://cb.example/x" if door == "api:conversations-messages" else None,
        caller_principal=caller_principal,
        origin="client",
        answer_status="answered",
        answer="the answer",
        delivery_status=status,
        created_at=now,
        updated_at=now,
    )


# -- get_conversation_message: a record reads for any grant-holder ------------


async def test_api_record_readable_by_its_invoking_caller(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))
    view = await ops.get_conversation_message("chat", "m1")
    assert view["message_id"] == "m1"
    assert view["caller_principal"] == "alice"


async def test_api_record_readable_by_another_grant_holder_as_projection(routed_record_store, monkeypatch):
    # Grant-gated: another authenticated non-admin grant-holder reads the record too, as the
    # caller-safe projection that withholds the route key's run detail.
    await create_record(
        routed_record_store,
        _record("m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("bob", is_admin=False))
    view = await ops.get_conversation_message("chat", "m1")
    assert view["message_id"] == "m1"
    assert "error" not in view


async def test_api_record_readable_by_admin(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    view = await ops.get_conversation_message("chat", "m1")
    assert view["message_id"] == "m1"


# -- the caller reads a projection, the admin reads the record ----------------

#: The internal detail of a turn that ran as the ROUTE's runs_as key — a principal the
#: invoking caller has no authority over — plus the delivery machine's own bookkeeping.
_INTERNAL_FIELDS = ("error", "attempts", "sends", "callback_url", "door", "our_identity")


async def test_a_non_admin_caller_never_reads_the_internal_turn_detail(routed_record_store, monkeypatch):
    # A denied turn stores the raw refusal, which names the route key's grants; the
    # caller reads the outcome and nothing about that principal.
    denial = "turn denied: access denied: POST /api/agents/foo/runs is not permitted for 'metrics-svc'"
    await create_record(
        routed_record_store,
        _record(
            "m1",
            door="api:conversations-messages",
            caller_principal="alice",
            status=DeliveryStatus.FAILED,
            error=denial,
        ),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))
    view = await ops.get_conversation_message("chat", "m1")

    assert view["message_id"] == "m1"
    assert view["answer"] == "the answer"
    assert view["delivery_status"] == "failed"
    for field in _INTERNAL_FIELDS:
        assert field not in view
    assert "metrics-svc" not in repr(view)


async def test_an_admin_reads_the_whole_record_including_the_internal_detail(routed_record_store, monkeypatch):
    denial = "turn denied: access denied for 'metrics-svc'"
    await create_record(
        routed_record_store,
        _record(
            "m1",
            door="api:conversations-messages",
            caller_principal="alice",
            status=DeliveryStatus.FAILED,
            error=denial,
        ),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    view = await ops.get_conversation_message("chat", "m1")

    assert view["error"] == denial
    for field in _INTERNAL_FIELDS:
        assert field in view


# -- get_conversation_message: a channel record reads as the projection -------


async def test_channel_record_readable_by_a_grant_holder_as_projection(routed_record_store, monkeypatch):
    # A channel record names no caller principal; grant-gated, a non-admin grant-holder still
    # reads it as the caller-safe projection.
    await create_record(
        routed_record_store,
        _record("c1", door="channel:twilio", caller_principal=None, status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))
    view = await ops.get_conversation_message("chat", "c1")
    assert view["message_id"] == "c1"
    assert "error" not in view


async def test_channel_record_readable_by_admin(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("c1", door="channel:twilio", caller_principal=None, status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    view = await ops.get_conversation_message("chat", "c1")
    assert view["message_id"] == "c1"


async def test_unknown_or_cross_route_record_is_404(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))
    with pytest.raises(NotFoundError, match="conversation record not found"):
        await ops.get_conversation_message("chat", "missing")
    # A record that exists under a DIFFERENT route is a 404 — it is not this route's record
    # to reveal even the existence of.
    with pytest.raises(NotFoundError, match="conversation record not found"):
        await ops.get_conversation_message("other-route", "m1")


# -- the projections publish the inbound text ---------------------------------


async def test_both_projections_carry_the_inbound_text(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))
    assert (await ops.get_conversation_message("chat", "m1"))["inbound_text"] == "ask m1"
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    assert (await ops.get_conversation_message("chat", "m1"))["inbound_text"] == "ask m1"


# -- list_conversation_threads: the route's readers ---------------------------

#: The one check's refusal of a route out of the caller's reach, the same text the route's own read gives.
_CHAT_OUT_OF_REACH = r"^route chat is not yours or does not exist$"


async def _seed_listed_thread(routed_record_store) -> None:
    await create_record(
        routed_record_store,
        _record("m1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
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
            _record(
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


# -- get_conversation_thread: the transcript ----------------------------------

_THREAD = "bridge:chat:alice/user-7"


async def _seed_thread(
    routed_record_store, *, caller_principal: str | None, door: str = "api:conversations-messages"
) -> None:
    now = time.time()
    for index in range(2):
        await create_record(
            routed_record_store,
            _record(
                f"t{index}",
                door=door,
                caller_principal=caller_principal,
                status=DeliveryStatus.DELIVERED,
                thread_id=_THREAD,
                created_at=now + index,
            ),
        )


async def test_a_thread_reads_oldest_first_for_a_grant_holder(routed_record_store, monkeypatch):
    serve_read_route_as_api(monkeypatch)
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert [item["message_id"] for item in read["items"]] == ["t0", "t1"]
    assert read["total"] == 2
    assert read["next_cursor"] is None
    assert read["order"] == "asc"
    # A route-keyed thread aggregates no linked person.
    assert read["person_id"] is None
    assert read["items"][0]["inbound_text"] == "ask t0"
    # The caller-safe projection, not the admin one.
    assert "error" not in read["items"][0]


async def test_an_admin_reads_the_whole_record_of_every_thread(routed_record_store, monkeypatch):
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert "error" in read["items"][0]
    assert "attempts" in read["items"][0]
    assert read["unreadable"] == 0


async def test_a_transcript_counts_an_unreadable_member(routed_record_redis, routed_record_store, monkeypatch):
    # A door-level check: a thread whose member row is gone is skipped and COUNTED on the
    # envelope's ``unreadable``, never a silently shorter transcript.
    await _seed_thread(routed_record_store, caller_principal="alice")
    routed_record_redis._hashes.pop(ConversationsSettings().keyspace.record_key("t0"))
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert [item["message_id"] for item in read["items"]] == ["t1"]
    assert read["unreadable"] == 1


async def test_a_thread_reads_for_another_grant_holder(routed_record_store, monkeypatch):
    # Grant-gated: a non-admin who did not invoke the turns still reads the thread, as the
    # caller-safe projection.
    serve_read_route_as_api(monkeypatch)
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("bob", is_admin=False))

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert [item["message_id"] for item in read["items"]] == ["t0", "t1"]
    assert "error" not in read["items"][0]


async def test_a_channel_thread_reads_for_a_grant_holder(routed_record_store, monkeypatch):
    # A channel thread names no caller principal; grant-gated, a non-admin grant-holder still
    # reads it as the caller-safe projection.
    await _seed_thread(routed_record_store, caller_principal=None, door="channel:twilio")
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))

    read = await ops.get_conversation_thread("chat", _THREAD)

    assert [item["message_id"] for item in read["items"]] == ["t0", "t1"]
    assert "error" not in read["items"][0]


async def test_reading_past_the_end_gets_an_empty_page_not_a_refusal(routed_record_store, monkeypatch):
    # A cursor past the end of a thread that reads is valid data, never a 404.
    serve_read_route_as_api(monkeypatch)
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))

    whole = await ops.get_conversation_thread("chat", _THREAD, page_size=1)
    last = await ops.get_conversation_thread("chat", _THREAD, cursor=whole["next_cursor"], page_size=1)
    past = SortedSetPosition(score=4_000_000_000.0, member="zz").to_token()
    read = await ops.get_conversation_thread("chat", _THREAD, cursor=past, page_size=1)

    assert last["next_cursor"] is None
    assert read["items"] == []
    assert read["total"] == 2
    assert read["next_cursor"] is None


async def test_an_unknown_thread_is_404(routed_record_store, monkeypatch):
    # A thread the route's index does not hold — never seen, or every record expired — is a
    # 404 whoever asks. An unknown route is its own loud 404.
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("bob", is_admin=False))
    with pytest.raises(NotFoundError, match="conversation thread not found"):
        await ops.get_conversation_thread("chat", "bridge:chat:nobody")
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(NotFoundError, match="conversation route not found"):
        await ops.get_conversation_thread("other-route", _THREAD)


async def test_an_unknown_route_is_a_loud_404_for_a_non_admin_too(routed_record_store, monkeypatch):
    # Grant-gated reads disclose route existence: a non-admin asking an unknown route gets the
    # loud route not-found, the same as an admin.
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("bob", is_admin=False))
    with pytest.raises(NotFoundError, match="conversation route not found"):
        await ops.get_conversation_thread("other-route", _THREAD)


async def test_the_transcript_pages(routed_record_store, monkeypatch):
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))

    first = await ops.get_conversation_thread("chat", _THREAD, page_size=1)
    second = await ops.get_conversation_thread("chat", _THREAD, cursor=first["next_cursor"], page_size=1)

    assert [item["message_id"] for item in first["items"]] == ["t0"]
    assert first["next_cursor"] is not None
    assert [item["message_id"] for item in second["items"]] == ["t1"]
    assert second["next_cursor"] is None


async def test_the_transcript_tails_newest_first_on_request(routed_record_store, monkeypatch):
    # The live-tail order a 5s monitor poll needs: page 1 is always the latest messages,
    # so a thread past one page still shows what just arrived.
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))

    first = await ops.get_conversation_thread("chat", _THREAD, page_size=1, order="desc")
    second = await ops.get_conversation_thread("chat", _THREAD, cursor=first["next_cursor"], page_size=1, order="desc")

    assert [item["message_id"] for item in first["items"]] == ["t1"]
    assert first["order"] == "desc"
    assert first["next_cursor"] is not None
    assert [item["message_id"] for item in second["items"]] == ["t0"]
    assert second["next_cursor"] is None


async def test_the_transcript_refuses_an_unknown_order(routed_record_store, monkeypatch):
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(BadRequestError, match="order must be one of"):
        await ops.get_conversation_thread("chat", _THREAD, order="newest")


async def test_the_transcript_refuses_a_blank_thread_id(routed_record_store, monkeypatch):
    # A blank id builds a well-formed key every other blank builds; the store raises a bare
    # ValueError on it, which would surface as an unmapped 500.
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    for blank in ("", "   "):
        with pytest.raises(BadRequestError, match="thread_id must be a non-blank"):
            await ops.get_conversation_thread("chat", blank)


async def test_the_transcript_refuses_a_malformed_cursor_and_a_bad_page_size(routed_record_store, monkeypatch):
    await _seed_thread(routed_record_store, caller_principal="alice")
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    with pytest.raises(BadRequestError, match="'cursor' is malformed"):
        await ops.get_conversation_thread("chat", _THREAD, cursor="not-a-cursor")
    with pytest.raises(BadRequestError, match="must be >= 1"):
        await ops.get_conversation_thread("chat", _THREAD, page_size=0)


# -- list_failed_conversations: admin-tier ------------------------------------


async def test_failed_listing_is_admin_only(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("f1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.FAILED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("alice", is_admin=False))
    with pytest.raises(ForbiddenError, match="restricted to administrators"):
        await ops.list_failed_conversations()


async def test_failed_listing_returns_only_failed_records_for_admin(routed_record_store, monkeypatch):
    await create_record(
        routed_record_store,
        _record("f1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.FAILED),
    )
    await create_record(
        routed_record_store,
        _record("d1", door="api:conversations-messages", caller_principal="alice", status=DeliveryStatus.DELIVERED),
    )
    resolve_caller_as(monkeypatch, ResolvedCaller("root", is_admin=True))
    listed = await ops.list_failed_conversations()
    assert listed["total"] == 1
    assert listed["items"][0]["message_id"] == "f1"
