"""Who names a connection before it goes, and the one notice of each other route's owner once it is gone."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.conversations import ROUTE_KIND, ApiConversationRoute, ChannelConversationRoute, ConversationRoute
from tai42_contract.ownership import KindNoun, RemovedRecords

from tai42_skeleton.access_control.write_audience import Addressee, UnknownAudienceError
from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.channels.notifications_sink import notification_id
from tai42_skeleton.conversations import cache, route_connection_referee
from tai42_skeleton.operations.conversations import route_registration

from .._fakes.addressing_channels import DeliverOnlyChannel
from .._fakes.conversation_operations import serve_operations_manager
from .conftest import RoutingRowsManager

#: The account whose end removed the connections: no principal row bears it any more.
ENDED = "usr-ended"


class _Line(DeliverOnlyChannel):
    connector_id = "acme"

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:  # pragma: no cover - unused
        return self.outcome(delivery, [])


def _route(name: str, *, owner: str, connection_id: str | None, channel: str = "line") -> ConversationRoute:
    return ChannelConversationRoute(
        route_name=name,
        door=f"channel:{channel}",
        target_kind="agent",
        target_name="relay",
        connection_id=connection_id,
        our_identity=f"account-of-{name}",
        owner=owner,
    )


@pytest.fixture
async def routes(process_app_bound: TaiMCP, monkeypatch: pytest.MonkeyPatch):
    manager = RoutingRowsManager()
    serve_operations_manager(monkeypatch, lambda: manager)
    monkeypatch.setattr("tai42_skeleton.conversations.cache.get_conversations_manager", lambda: manager)
    monkeypatch.setattr(cache, "get_conversations_manager", lambda: manager)
    for route in (
        _route("b", owner="usr-2", connection_id="c-1"),
        _route("a", owner="usr-1", connection_id="c-1"),
        _route("own", owner=ENDED, connection_id="c-1"),
        _route("standing", owner="usr-1", connection_id="c-2"),
        _route("typed", owner="usr-1", connection_id=None),
        ApiConversationRoute(
            route_name="api", door="api:conversations-messages", target_kind="agent", target_name="relay", owner="usr-1"
        ),
    ):
        await manager.put_route(route)
    registry = process_app_bound._channel_registry
    registry.reset()
    registry.register("line", _Line())
    yield manager
    registry.reset()


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    written: list[dict[str, Any]] = []

    async def _record(message: str, **fields: Any) -> None:
        written.append({"message": message, **fields})

    async def _addressee(principal: str) -> Addressee:
        if principal == ENDED:
            raise UnknownAudienceError(principal)
        return Addressee(principal=principal, kind="human")

    monkeypatch.setattr(route_connection_referee, "record_notification", _record)
    monkeypatch.setattr(route_connection_referee, "addressee_of", _addressee)
    return written


@pytest.fixture
def connector_noun(monkeypatch: pytest.MonkeyPatch) -> None:
    descriptor = SimpleNamespace(noun=KindNoun(one="number", many="numbers"))
    monkeypatch.setattr(route_connection_referee, "get_connector", lambda _id: SimpleNamespace(descriptor=descriptor))


async def _locks_nothing(_names: object) -> None:
    raise AssertionError("no route is written")


async def _told(kind: Any, *names: str) -> None:
    told = route_registration().told
    assert told is not None
    await told(RemovedRecords(kind=kind, names=names), _locks_nothing)


@pytest.mark.usefixtures("routes")
async def test_the_referee_answers_every_route_naming_an_asked_connection() -> None:
    held = await route_connection_referee._route_connection_referee(frozenset({"c-1", "c-free"}))

    assert {name: [holder.name for holder in holders] for name, holders in held.items()} == {"c-1": ["a", "b", "own"]}
    holder = held["c-1"][0]
    assert (holder.kind, holder.owned_kind) == ("conversation route", ROUTE_KIND.key)
    assert holder.summary == "conversation route 'a' answers from connection c-1"


async def test_the_referee_raises_on_a_route_it_cannot_read(routes, monkeypatch) -> None:
    async def _one_unreadable() -> tuple[dict[str, ConversationRoute], int]:
        return {}, 1

    monkeypatch.setattr(routes, "list_routes", _one_unreadable)

    with pytest.raises(RuntimeError, match=r"^1 stored conversation route\(s\) could not be read$"):
        await route_connection_referee._route_connection_referee(frozenset({"c-1"}))


def test_the_referee_is_armed_for_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    app = TaiMCP(name="route-connection-referee")
    monkeypatch.setattr(instance, "_app", app)
    from tai42_contract.app import tai42_app

    with tai42_app.bound(app):
        route_connection_referee.register_route_connection_referee()

    assert app.tools.delete_referees(CONNECTION_KIND.key) == [route_connection_referee._route_connection_referee]


@pytest.mark.usefixtures("routes", "connector_noun")
async def test_each_other_owner_of_a_route_naming_a_removed_connection_is_told(notices) -> None:
    await _told(CONNECTION_KIND, "c-1")

    assert [(notice["address"].principal, notice["message"]) for notice in notices] == [
        ("usr-1", "connection c-1 does not exist (deleted). Name another number on a, or delete it."),
        ("usr-2", "connection c-1 does not exist (deleted). Name another number on b, or delete it."),
    ]
    assert [notice["subject"].about for notice in notices] == [
        {"kind": "routes", "name": "a"},
        {"kind": "routes", "name": "b"},
    ]
    assert [notice["notification_id"] for notice in notices] == [
        notification_id("route", "a", "c-1"),
        notification_id("route", "b", "c-1"),
    ]


@pytest.mark.usefixtures("routes")
async def test_a_notice_names_the_plain_noun_where_the_connector_is_not_installed(notices) -> None:
    await _told(CONNECTION_KIND, "c-2")

    assert [notice["message"] for notice in notices] == [
        "connection c-2 does not exist (deleted). Name another connection on standing, or delete it."
    ]


@pytest.mark.usefixtures("routes")
async def test_the_removal_of_another_kind_tells_no_route_s_owner(notices) -> None:
    await _told(ROUTE_KIND, "c-1")

    assert notices == []
