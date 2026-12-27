"""The routing rows the read doors serve, the manager whose routing table holds them alone, the
record store the read-door tests write through, and the principal a read acts as."""

from __future__ import annotations

import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.conversations import ApiConversationRoute, ChannelConversationRoute, ConversationRoute
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.ownership import check as check_module

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .conftest import ResolvedCaller, resolve_caller_as
from .fake_record_redis import FakeRecordRedis

#: The route the fake routing table holds unless a test serves others, so a read on any other name is a 404.
READ_ROUTE = ChannelConversationRoute(
    owner="svc",
    route_name="chat",
    door="channel:twilio",
    target_kind="agent",
    target_name="relay",
    runs_as="svc",
    our_identity="+15550001111",
    runs_as_fingerprint="fp",
)


class RoutingRowsManager(BaseConversationsManager):
    """A non-in-memory routing-row store holding ``routes`` alone, so ``_require_backend`` admits the read door."""

    @property
    def durable(self) -> bool:
        return True

    def __init__(self, *routes: ConversationRoute) -> None:
        super().__init__(ConversationsSettings())
        self._routes = {route.route_name: route for route in routes or (READ_ROUTE,)}

    async def rewrite_route(self, route):
        raise NotImplementedError

    async def put_route(self, route):
        raise NotImplementedError

    async def get_route(self, route_name):
        return self._routes.get(route_name)

    async def route_ownership(self, route_name):
        raise NotImplementedError

    async def delete_route(self, route_name):
        return False

    async def list_routes(self):
        return dict(self._routes), 0


#: The read route's name as an ``api`` row, for reads exercised over an api-door thread.
API_READ_ROUTE = ApiConversationRoute(
    owner="svc",
    route_name=READ_ROUTE.route_name,
    door="api:conversations-messages",
    target_kind="agent",
    target_name="relay",
    runs_as="svc",
    callback_url="https://cb.example/x",
    runs_as_fingerprint="fp",
)


def serve_read_route_as_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the read route an ``api`` row, for a read over an api-door thread."""
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: RoutingRowsManager(API_READ_ROUTE))


def serve_read_route_with(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    """Make the read route ``READ_ROUTE`` with ``fields`` over it: its sharing, its enabled flag."""
    route = READ_ROUTE.model_copy(update=fields)
    serve_read_routes(monkeypatch, route)


def serve_read_routes(monkeypatch: pytest.MonkeyPatch, *routes: ConversationRoute) -> None:
    """Make ``routes`` the routing table's rows, and nothing else."""
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: RoutingRowsManager(*routes))


def answer_record(
    message_id: str,
    *,
    door: str,
    caller_principal: str | None,
    status: DeliveryStatus,
    error: str | None = None,
    thread_id: str | None = None,
    client_address: str = "user-7",
    created_at: float | None = None,
    route_name: str = READ_ROUTE.route_name,
) -> ConversationRecord:
    """An answered client record ``message_id`` on ``route_name`` whose delivery stands at ``status``."""
    now = created_at if created_at is not None else time.time()
    return ConversationRecord(
        error=error,
        message_id=message_id,
        route_name=route_name,
        door=door,  # type: ignore[arg-type]
        thread_id=thread_id or f"bridge:{route_name}:{message_id}",
        client_address=client_address,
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


@contextmanager
def reading_as(monkeypatch: pytest.MonkeyPatch, principal: str, *, is_admin: bool = False) -> Iterator[None]:
    """Act as ``principal`` under access control on, its role reading every feature, for the block.

    The caller the operations resolve and the acting principal the one check reads are the same one.
    """

    async def _every_feature(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags)

    set_access_control(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", _every_feature)
    resolve_caller_as(monkeypatch, ResolvedCaller(principal, is_admin=is_admin))
    with bound_caller_identity(principal, is_admin=is_admin):
        yield


@pytest.fixture
def the_route_owner_reading(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The read route's owner, no administrator, is the acting principal of the test."""
    with reading_as(monkeypatch, READ_ROUTE.owner):
        yield


@pytest.fixture
def routed_record_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRecordRedis:
    """A faked record redis whose routing table, and the operations' manager, hold ``READ_ROUTE`` alone."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    # The create writes the thread indexes only while the route still routes, and the
    # fake routing table these doors read holds exactly this one name.
    fake.seed_route(READ_ROUTE.route_name)
    monkeypatch.setattr(records_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: RoutingRowsManager())
    return fake


@pytest.fixture
def routed_record_store(routed_record_redis: FakeRecordRedis) -> ConversationRecordStore:
    """The record store on ``routed_record_redis``."""
    return ConversationRecordStore(ConversationsSettings())
