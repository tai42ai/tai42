"""The failed-delivery listing: the failed records of the routes the caller reads.

The caller's own routes and the enabled routes shared with it, decided by the one check as the
routes listing decides them; a record of a route the caller owns is served whole, one of a
route shared with it as the caller projection, and a record of a route no row names is left out.
"""

from __future__ import annotations

import pytest
from tai42_contract.conversations import AnswerPart

from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK, masked_part
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops

from .conftest import create_record
from .fake_record_redis import FakeRecordRedis
from .read_doors_harness import (
    API_READ_ROUTE,
    READ_ROUTE,
    answer_record,
    reading_as,
    routed_record_redis,
    routed_record_store,
    serve_read_routes,
)

pytestmark = pytest.mark.usefixtures(routed_record_redis.__name__, routed_record_store.__name__)

#: ``svc``'s route ``chat``, shared with ``bob``; ``carol``'s private route ``other``.
_CHAT = READ_ROUTE.model_copy(update={"visibility": "shared", "shared_with": ["bob"]})
_OTHER = READ_ROUTE.model_copy(update={"route_name": "other", "owner": "carol"})


@pytest.fixture
async def failed_on_two_routes(routed_record_redis: FakeRecordRedis, routed_record_store) -> None:
    """A failed and a delivered record on ``chat``, a failed one on ``other``, both routes served."""
    routed_record_redis.seed_route(_OTHER.route_name)
    for message_id, route_name, status in (
        ("f-chat", "chat", DeliveryStatus.FAILED),
        ("d-chat", "chat", DeliveryStatus.DELIVERED),
        ("f-other", "other", DeliveryStatus.FAILED),
    ):
        record = answer_record(
            message_id, door="channel:twilio", caller_principal=None, status=status, error="boom", route_name=route_name
        )
        await create_record(routed_record_store, record)


@pytest.mark.usefixtures(failed_on_two_routes.__name__)
@pytest.mark.parametrize("is_admin", [False, True])
async def test_the_route_owner_lists_its_failed_records_whole(monkeypatch, is_admin):
    serve_read_routes(monkeypatch, _CHAT, _OTHER)
    with reading_as(monkeypatch, "svc", is_admin=is_admin):
        listed = await ops.list_failed_conversations()
    assert [item["message_id"] for item in listed["items"]] == ["f-chat"]
    assert listed["total"] == 1
    assert listed["items"][0]["error"] == "boom"


@pytest.mark.usefixtures(failed_on_two_routes.__name__)
async def test_a_sharee_lists_a_shared_routes_failed_records_as_the_caller_projection(monkeypatch):
    serve_read_routes(monkeypatch, _CHAT, _OTHER)
    with reading_as(monkeypatch, "bob"):
        listed = await ops.list_failed_conversations()
    assert [item["message_id"] for item in listed["items"]] == ["f-chat"]
    assert "error" not in listed["items"][0]


async def test_the_principal_a_failed_answers_address_names_lists_a_masked_code_masked(
    routed_record_store, monkeypatch
):
    route = API_READ_ROUTE.model_copy(update={"visibility": "shared", "shared_with": ["bob"]})
    serve_read_routes(monkeypatch, route)
    part = masked_part(AnswerPart(message="Send LINK-ABCDEFGH from your other chat."))
    record = answer_record(
        "f-code",
        door="api:conversations-messages",
        caller_principal="bob",
        status=DeliveryStatus.FAILED,
        client_address="bob/user-7",
    )
    await create_record(routed_record_store, record.model_copy(update={"answer": part.message, "answer_parts": [part]}))
    with reading_as(monkeypatch, "bob"):
        [listed] = (await ops.list_failed_conversations())["items"]
    assert listed["answer"] == f"Send {PAIR_CODE_MASK} from your other chat."
    assert "LINK-ABCDEFGH" not in str(listed)


@pytest.mark.usefixtures(failed_on_two_routes.__name__)
async def test_a_disabled_shared_route_leaves_its_sharees_listing(monkeypatch):
    serve_read_routes(monkeypatch, _CHAT.model_copy(update={"enabled": False}), _OTHER)
    with reading_as(monkeypatch, "bob"):
        listed = await ops.list_failed_conversations()
    assert listed["items"] == []
    assert listed["total"] == 0


@pytest.mark.usefixtures(failed_on_two_routes.__name__)
async def test_an_administrator_owning_and_shared_nothing_lists_nothing(monkeypatch):
    serve_read_routes(monkeypatch, _CHAT, _OTHER)
    with reading_as(monkeypatch, "root", is_admin=True):
        listed = await ops.list_failed_conversations()
    assert listed["items"] == []
    assert listed["total"] == 0


@pytest.mark.usefixtures(failed_on_two_routes.__name__)
async def test_a_failed_record_of_a_route_no_row_names_is_left_out(monkeypatch):
    serve_read_routes(monkeypatch, _CHAT)
    with reading_as(monkeypatch, "carol"):
        listed = await ops.list_failed_conversations()
    assert listed["items"] == []


@pytest.mark.usefixtures(failed_on_two_routes.__name__)
async def test_the_listing_counts_an_unreadable_failed_member(routed_record_redis: FakeRecordRedis, monkeypatch):
    routed_record_redis._hashes.pop(ConversationsSettings().keyspace.record_key("f-other"))
    serve_read_routes(monkeypatch, _CHAT, _OTHER)
    with reading_as(monkeypatch, "svc"):
        listed = await ops.list_failed_conversations()
    assert [item["message_id"] for item in listed["items"]] == ["f-chat"]
    assert listed["unreadable"] == 1
