"""The conversation route kind's ownership registration: none without a durable backend, an unreadable row raised."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from tai42_contract.conversations import ROUTE_KIND, ApiConversationRoute, ConversationRoute
from tai42_contract.ownership import ExistenceQuery, OwnerRewrite

import tai42_skeleton.operations.conversations as conversations_ops
from tai42_skeleton.access_control.principals_mixin import PrincipalGuard
from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations.conversations import route_registration
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.ownership import principal_end
from tai42_skeleton.ownership.end_rows import WorksOn
from tai42_skeleton.ownership.team_things import list_team_things

from .._fakes.conversation_operations import serve_operations_manager

PRINCIPAL = "usr-1"


class _OneUnreadableRow(InMemoryConversationsManager):
    """A durable backend whose one indexed route row cannot be read."""

    @property
    def durable(self) -> bool:
        return True

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return {}, 1


class _OneRoute(InMemoryConversationsManager):
    """A durable backend holding one ``api`` route of the principal's, its callback signed by a secret of theirs."""

    def __init__(self) -> None:
        super().__init__(ConversationsSettings())
        self.route: ConversationRoute = ApiConversationRoute(
            route_name="line",
            door="api:conversations-messages",
            target_kind="tool",
            target_name="echo-tool",
            callback_url="https://example.com/cb",
            callback_secret="sec-1",
            runs_as="k-1",
            runs_as_fingerprint="fp",
            owner=PRINCIPAL,
        )

    @property
    def durable(self) -> bool:
        return True

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return {self.route.route_name: self.route}, 0

    async def rewrite_route(self, route: ConversationRoute) -> bool:
        self.route = route
        return True


def _install(monkeypatch: pytest.MonkeyPatch, manager: BaseConversationsManager) -> None:
    """``manager`` the conversations manager, the route kind the one registered kind."""
    serve_operations_manager(monkeypatch, lambda: manager)
    app = TaiMCP(name="route-ownership")
    app.ownership.register(route_registration())
    monkeypatch.setattr(instance, "_app", app)


@pytest.fixture
def no_conversations_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, InMemoryConversationsManager(ConversationsSettings()))


class _Guard(PrincipalGuard):
    def __init__(self) -> None:
        self.connection: Any = None

    async def read(self, user_id: str) -> dict[str, Any]:
        return {"user_id": user_id, "display_name": "Max", "kind": "human"}


@pytest.fixture
def no_receipts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(_conn: Any, _principal: str) -> int:
        return 0

    monkeypatch.setattr(principal_end, "pending_receipts_on", none)


@pytest.mark.usefixtures("no_conversations_backend")
async def test_the_listings_answer_no_route_without_a_durable_backend() -> None:
    registration = route_registration()
    query = ExistenceQuery(caller=PRINCIPAL, owners=None, after_name=None, limit=10)

    assert await registration.list_by_owner(PRINCIPAL) == []
    assert await registration.list_for_existence(query) == []
    assert await registration.records_named(["r"]) == []


@pytest.mark.usefixtures("process_app_bound", "no_conversations_backend", "no_receipts")
@pytest.mark.parametrize("kind", ["disabled", "removed"])
async def test_an_end_holding_nothing_works_on_nothing_without_a_durable_backend(
    kind: Literal["disabled", "removed"],
) -> None:
    listed = await principal_end.list_principal_end(_Guard(), PRINCIPAL, kind)

    assert listed.works_on == WorksOn()


@pytest.mark.usefixtures("no_conversations_backend")
async def test_the_existence_view_lists_no_route_without_a_durable_backend() -> None:
    page = await list_team_things("admin", owners=None, kind=ROUTE_KIND.key, after=None)

    assert page.items == []
    assert page.next is None


@pytest.mark.usefixtures("no_receipts")
async def test_an_end_raises_on_an_unreadable_route_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _OneUnreadableRow(ConversationsSettings()))

    with pytest.raises(RuntimeError, match=r"^1 stored conversation route\(s\) could not be read$"):
        await principal_end.list_principal_end(_Guard(), PRINCIPAL, "removed")


async def test_a_change_of_owner_empties_the_secret_that_signs_the_route_s_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = _OneRoute()
    _install(monkeypatch, routes)
    move = OwnerRewrite(name="line", owner="usr-2", transferred_by="admin", transferred_at=datetime.now(UTC))

    await route_registration().rewrite_owner(move, routes.route)

    moved = routes.route
    assert (moved.owner, moved.runs_as, moved.callback_url) == ("usr-2", None, "https://example.com/cb")
    assert moved.callback_secret is None


async def test_a_disable_and_an_enable_keep_the_secret_that_signs_the_route_s_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = _OneRoute()
    _install(monkeypatch, routes)

    for enabled in (False, True):
        await route_registration().write_enabled("line", routes.route, enabled)
        assert (routes.route.enabled, routes.route.callback_secret) == (enabled, "sec-1")


def test_the_registration_s_share_route_is_the_route_s_share_door() -> None:
    # The router declares each operation's route.
    importlib.import_module("tai42_skeleton.routers.conversations")
    door = operation_metadata_of(conversations_ops.share_conversation_route)
    assert route_registration().share_route == door.route_template
