"""The conversation route kind's ownership registration: none without a durable backend, an unreadable row raised."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from tai42_contract.conversations import ROUTE_KIND, ConversationRoute
from tai42_contract.ownership import ExistenceQuery

import tai42_skeleton.operations.conversations as conversations_ops
from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations.conversations import route_registration
from tai42_skeleton.ownership import principal_end
from tai42_skeleton.ownership.end_rows import WorksOn
from tai42_skeleton.ownership.team_things import list_team_things

PRINCIPAL = "usr-1"


class _OneUnreadableRow(InMemoryConversationsManager):
    """A durable backend whose one indexed route row cannot be read."""

    @property
    def durable(self) -> bool:
        return True

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return {}, 1


def _install(monkeypatch: pytest.MonkeyPatch, manager: BaseConversationsManager) -> None:
    """``manager`` the conversations manager, the route kind the one registered kind."""
    monkeypatch.setattr(conversations_ops, "get_conversations_manager", lambda: manager)
    app = TaiMCP(name="route-ownership")
    app.ownership.register(route_registration())
    monkeypatch.setattr(instance, "_app", app)


@pytest.fixture
def no_conversations_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, InMemoryConversationsManager(ConversationsSettings()))


class _Guard:
    connection: Any = None

    async def read(self, principal: str) -> dict[str, Any]:
        return {"user_id": principal, "display_name": "Max", "kind": "human"}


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


@pytest.mark.usefixtures("no_conversations_backend", "no_receipts")
@pytest.mark.parametrize("kind", ["disabled", "removed"])
async def test_an_end_holding_nothing_works_on_nothing_without_a_durable_backend(
    kind: Literal["disabled", "removed"],
) -> None:
    listed = await principal_end.list_principal_end(_Guard(), PRINCIPAL, kind)  # pyright: ignore[reportArgumentType]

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
        await principal_end.list_principal_end(_Guard(), PRINCIPAL, "removed")  # pyright: ignore[reportArgumentType]
