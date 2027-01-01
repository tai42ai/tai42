"""The thread-mode read: the route's readers', decided by the one check as the route's own read is.

Its owner, and its sharees while it is enabled, read the mode; anyone else, the route unknown or
not, meets the one check's 404, and a sharee of a disabled route its 409.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.conversations import Person
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import mode_store as mode_store_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import backend

from .conftest import person_address
from .read_doors_harness import READ_ROUTE, reading_as, routed_record_redis, serve_read_routes

pytestmark = pytest.mark.usefixtures(routed_record_redis.__name__)

_PERSON_ID = "0b6c2a52-6f3e-4a8e-9d55-2f4f8e7c1a90"
#: A route the owner shares with ``bob``, and another route of the same owner shared with nobody.
_OPEN = READ_ROUTE.model_copy(update={"route_name": "open", "visibility": "shared", "shared_with": ["bob"]})
_SECRET = READ_ROUTE.model_copy(update={"route_name": "secret", "initial_mode": "manual"})


@pytest.fixture(autouse=True)
def _open_and_secret(routed_record_redis, monkeypatch):
    monkeypatch.setattr(persons_module, "client_ctx", client_ctx_yielding(routed_record_redis))
    monkeypatch.setattr(mode_store_module, "client_ctx", client_ctx_yielding(routed_record_redis))
    monkeypatch.setattr(target_config_module, "client_ctx", client_ctx_yielding(routed_record_redis))
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: backend.get_conversations_manager())
    serve_read_routes(monkeypatch, _OPEN, _SECRET)


async def test_a_route_out_of_reach_is_the_same_404_as_an_unknown_route(monkeypatch):
    with reading_as(monkeypatch, "bob"):
        for route_name in ("secret", "nosuch"):
            with pytest.raises(RecordOutOfReachError, match=rf"^route {route_name} is not yours or does not exist$"):
                await ops.get_conversation_thread_mode(route_name, f"bridge:{route_name}:+15550002222")


async def test_a_sharee_of_an_enabled_route_reads_the_mode(monkeypatch):
    with reading_as(monkeypatch, "bob"):
        mode = await ops.get_conversation_thread_mode("open", "bridge:open:+15550002222")
    assert mode == {"thread_id": "bridge:open:+15550002222", "mode": "agent", "source": "route"}


async def test_a_sharee_of_a_disabled_route_is_refused_and_its_owner_reads(monkeypatch):
    serve_read_routes(monkeypatch, _OPEN.model_copy(update={"enabled": False}), _SECRET)
    with reading_as(monkeypatch, "bob"), pytest.raises(RecordDisabledError, match=r"^route open is disabled$"):
        await ops.get_conversation_thread_mode("open", "bridge:open:+15550002222")
    with reading_as(monkeypatch, "svc"):
        mode = await ops.get_conversation_thread_mode("open", "bridge:open:+15550002222")
    assert mode == {"thread_id": "bridge:open:+15550002222", "mode": "agent", "source": "route"}


async def test_a_person_thread_read_through_a_route_the_caller_reads_gets_the_mode_in_force(
    routed_record_redis, monkeypatch
):
    routed_record_redis.seed_person(
        Person(
            person_id=_PERSON_ID,
            target_kind="agent",
            target_name="relay",
            created_at=datetime.now(UTC),
            addresses=[
                person_address("+15550002222", routes=("open",)),
                person_address("+15550003333", routes=("secret",)),
            ],
        )
    )
    with reading_as(monkeypatch, "bob"):
        mode = await ops.get_conversation_thread_mode("open", person_thread_id(_PERSON_ID))
    assert mode == {"thread_id": person_thread_id(_PERSON_ID), "mode": "manual", "source": "route"}
