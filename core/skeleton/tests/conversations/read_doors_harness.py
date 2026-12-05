"""The routing row the read doors serve, the manager whose routing table holds it alone, and the
record store the read-door tests write through."""

from __future__ import annotations

import pytest
from tai42_contract.conversations import ApiConversationRoute, ChannelConversationRoute, ConversationRoute
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops

from .fake_record_redis import FakeRecordRedis

#: The one route the fake routing table holds, so a read on any other name is a 404.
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


class SingleRouteManager(BaseConversationsManager):
    """A non-in-memory routing-row store so ``_require_backend`` admits the read door."""

    @property
    def durable(self) -> bool:
        return True

    def __init__(self, route: ConversationRoute = READ_ROUTE) -> None:
        super().__init__(ConversationsSettings())
        self._route = route

    async def rewrite_route(self, route):
        raise NotImplementedError

    async def put_route(self, route):
        raise NotImplementedError

    async def get_route(self, route_name):
        return self._route if route_name == self._route.route_name else None

    async def delete_route(self, route_name):
        return False

    async def list_routes(self):
        return {self._route.route_name: self._route}, 0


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
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: SingleRouteManager(API_READ_ROUTE))


@pytest.fixture
def routed_record_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRecordRedis:
    """A faked record redis whose routing table, and the operations' manager, hold ``READ_ROUTE`` alone."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    # The create writes the thread indexes only while the route still routes, and the
    # fake routing table these doors read holds exactly this one name.
    fake.seed_route(READ_ROUTE.route_name)
    monkeypatch.setattr(records_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: SingleRouteManager())
    return fake


@pytest.fixture
def routed_record_store(routed_record_redis: FakeRecordRedis) -> ConversationRecordStore:
    """The record store on ``routed_record_redis``."""
    return ConversationRecordStore(ConversationsSettings())
