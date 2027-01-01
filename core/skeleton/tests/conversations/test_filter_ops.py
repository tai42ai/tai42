"""The filter/search OPERATIONS on top of the store scans: the thread listing's
``status``/``address`` filters and its ``truncated`` envelope field, the transcript ``q``
filter, and the route message-search leg, the route's readers' as the listing is.

Reuses the read-door test rig (the routing-rows manager, the fake record redis, the acting principal)."""

from __future__ import annotations

import time

import pytest
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.conversations import record_query as record_query_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError

from .conftest import create_record
from .read_doors_harness import (
    reading_as,
    routed_record_redis,
    routed_record_store,
    serve_read_route_as_api,
    serve_read_route_with,
    the_route_owner_reading,
)

pytestmark = pytest.mark.usefixtures(routed_record_redis.__name__, routed_record_store.__name__)

_THREAD = "bridge:chat:alice/user-7"


def _record(
    message_id: str, *, thread_id: str, status: DeliveryStatus, created_at: float, **over
) -> ConversationRecord:
    fields = {
        "message_id": message_id,
        "route_name": "chat",
        "door": "api:conversations-messages",
        "thread_id": thread_id,
        "client_address": "alice/user-7",
        "callback_url": "https://cb.example/x",
        "caller_principal": "alice",
        "origin": "client",
        "inbound_text": f"ask {message_id}",
        "answer_status": "answered",
        "answer": f"answer {message_id}",
        "delivery_status": status,
        "created_at": created_at,
        "updated_at": created_at,
    }
    fields.update(over)
    return ConversationRecord(**fields)  # type: ignore[arg-type]


# -- thread listing filters --------------------------------------------------


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_thread_listing_filters_by_status(routed_record_store):
    now = time.time()
    await create_record(
        routed_record_store,
        _record("d0", thread_id="bridge:chat:+1000", status=DeliveryStatus.DELIVERED, created_at=now),
    )
    await create_record(
        routed_record_store,
        _record("f0", thread_id="bridge:chat:+2000", status=DeliveryStatus.FAILED, created_at=now + 1),
    )

    listed = await ops.list_conversation_threads("chat", status="failed")

    assert [item["thread_id"] for item in listed["items"]] == ["bridge:chat:+2000"]
    assert listed["truncated"] is False


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_thread_listing_rejects_an_unknown_status(routed_record_store):
    with pytest.raises(BadRequestError, match="status must be one of"):
        await ops.list_conversation_threads("chat", status="nope")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_thread_listing_filters_by_address(routed_record_store):
    now = time.time()
    await create_record(
        routed_record_store,
        _record("a0", thread_id="bridge:chat:+15550002222", status=DeliveryStatus.DELIVERED, created_at=now),
    )
    await create_record(
        routed_record_store,
        _record("a1", thread_id="bridge:chat:+15559990000", status=DeliveryStatus.DELIVERED, created_at=now + 1),
    )

    listed = await ops.list_conversation_threads("chat", address="2222")

    assert [item["thread_id"] for item in listed["items"]] == ["bridge:chat:+15550002222"]


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_the_thread_envelope_carries_the_truncated_field(routed_record_store, monkeypatch):
    monkeypatch.setattr(record_query_module, "_FILTER_THREAD_SCAN", 1)
    now = time.time()
    for index in range(3):
        await create_record(
            routed_record_store,
            _record(
                f"m{index}",
                thread_id=f"bridge:chat:+100{index}",
                status=DeliveryStatus.DELIVERED,
                created_at=now + index,
            ),
        )
    listed = await ops.list_conversation_threads("chat", status="failed")

    assert listed["truncated"] is True
    assert listed["examined"] == 1
    assert listed["next_cursor"] is not None


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_an_unfiltered_thread_listing_is_never_truncated(routed_record_store):
    now = time.time()
    await create_record(
        routed_record_store,
        _record("d0", thread_id="bridge:chat:+1000", status=DeliveryStatus.DELIVERED, created_at=now),
    )

    listed = await ops.list_conversation_threads("chat")

    assert listed["truncated"] is False
    # An unfiltered total is still the indexed count.
    assert listed["total"] == 1


# -- transcript q filter -----------------------------------------------------


async def _seed_thread(routed_record_store) -> None:
    now = time.time()
    await create_record(
        routed_record_store,
        _record("t0", thread_id=_THREAD, status=DeliveryStatus.DELIVERED, created_at=now, inbound_text="a widget"),
    )
    await create_record(
        routed_record_store,
        _record("t1", thread_id=_THREAD, status=DeliveryStatus.DELIVERED, created_at=now + 1, inbound_text="hello"),
    )


async def test_the_transcript_q_filters_and_carries_truncated(routed_record_store, monkeypatch):
    serve_read_route_as_api(monkeypatch)
    await _seed_thread(routed_record_store)

    # The api thread's own principal reads it beside the route's readers.
    with reading_as(monkeypatch, "alice"):
        read = await ops.get_conversation_thread("chat", _THREAD, q="widget")

    assert [item["message_id"] for item in read["items"]] == ["t0"]
    assert read["total"] == 1
    assert read["truncated"] is False
    assert read["examined"] == 2


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_a_transcript_q_matching_nothing_is_an_empty_page_not_a_404(routed_record_store, monkeypatch):
    serve_read_route_as_api(monkeypatch)
    await _seed_thread(routed_record_store)

    read = await ops.get_conversation_thread("chat", _THREAD, q="zzz-no-match")

    assert read["items"] == []
    assert read["total"] == 0


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_an_unfiltered_transcript_still_404s_an_unknown_thread(routed_record_store, monkeypatch):
    serve_read_route_as_api(monkeypatch)
    await _seed_thread(routed_record_store)
    with pytest.raises(NotFoundError, match="conversation thread not found"):
        await ops.get_conversation_thread("chat", "bridge:chat:nobody")


# -- route message search ----------------------------------------------------


async def _seed_two_threads(routed_record_store) -> None:
    now = time.time()
    await create_record(
        routed_record_store,
        _record(
            "a0",
            thread_id="bridge:chat:+1000",
            status=DeliveryStatus.DELIVERED,
            created_at=now,
            inbound_text="widget a",
        ),
    )
    await create_record(
        routed_record_store,
        _record(
            "b0",
            thread_id="bridge:chat:+2000",
            status=DeliveryStatus.FAILED,
            created_at=now + 1,
            answer="widget b",
            error="boom",
        ),
    )


@pytest.mark.parametrize("is_admin", [False, True])
async def test_the_route_owner_searches_whole_records_across_threads(routed_record_store, monkeypatch, is_admin):
    await _seed_two_threads(routed_record_store)
    with reading_as(monkeypatch, "svc", is_admin=is_admin):
        found = await ops.search_conversation_messages("chat", q="widget")

    assert {item["message_id"] for item in found["items"]} == {"a0", "b0"}
    assert found["total"] == 2
    assert found["truncated"] is False
    assert found["examined"] == 2
    # The whole record, its internal ``error`` the failed turn's cause, as the transcript serves the owner.
    boom = next(item for item in found["items"] if item["message_id"] == "b0")
    assert boom["error"] == "boom"


async def test_a_sharee_searches_the_caller_projection(routed_record_store, monkeypatch):
    await _seed_two_threads(routed_record_store)
    serve_read_route_with(monkeypatch, visibility="shared", shared_with=["bob"])
    with reading_as(monkeypatch, "bob"):
        found = await ops.search_conversation_messages("chat", q="widget")

    assert {item["message_id"] for item in found["items"]} == {"a0", "b0"}
    # A sharee reads the projection the transcript serves it: the route key's run detail withheld.
    assert all("error" not in item for item in found["items"])


async def test_an_administrator_who_neither_owns_nor_is_shared_the_route_searches_nothing(
    routed_record_store, monkeypatch
):
    await _seed_two_threads(routed_record_store)
    with (
        reading_as(monkeypatch, "root", is_admin=True),
        pytest.raises(RecordOutOfReachError, match=r"^route chat is not yours or does not exist$"),
    ):
        await ops.search_conversation_messages("chat", q="widget")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_message_search_rejects_a_blank_q(routed_record_store):
    with pytest.raises(BadRequestError, match="q must be a non-blank"):
        await ops.search_conversation_messages("chat", q="   ")


@pytest.mark.usefixtures(the_route_owner_reading.__name__)
async def test_message_search_unknown_route_is_out_of_reach(routed_record_store):
    with pytest.raises(RecordOutOfReachError, match=r"^route other-route is not yours or does not exist$"):
        await ops.search_conversation_messages("other-route", q="widget")
