"""The conversation route as a kind of place: its records in reach, each with its target, and the save of its lines."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversations import (
    ROUTE_KIND,
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationRoute,
)
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.app import instance
from tai42_skeleton.app.conversion_place_kinds import register_platform_conversion_place_kinds
from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.media_formats import places
from tai42_skeleton.media_formats.places import ConversionPlaceKind, ConversionPlaceRecord, conversion_place_kind
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations.routes import route_place_kind
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RUN_KIND

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.conversation_operations import serve_operations_manager
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from ..conversations.conftest import RoutingRowsManager

_LINE = ConversionLine(from_format="application/pdf", to_format="text/plain")
_OTHER_LINE = ConversionLine(from_format="text/csv", to_format="text/plain")


class _Tools:
    """A registry whose one model call is ``ask``."""

    async def run_kind(self, key: str) -> str:
        return MODEL_CALL_RUN_KIND if key == "ask" else "tool"


@pytest.fixture
def routes(monkeypatch: pytest.MonkeyPatch) -> RoutingRowsManager:
    """The stored routes, access control off."""
    manager = RoutingRowsManager()
    serve_operations_manager(monkeypatch, lambda: manager)
    monkeypatch.setattr(instance, "_app", SimpleNamespace(tools=_Tools()))
    set_access_control(monkeypatch, enable=False)
    return manager


@pytest.fixture
def kind() -> ConversionPlaceKind:
    return route_place_kind()


def _api_route(route_name: str, **fields: Any) -> ConversationRoute:
    given = {"target_kind": "tool", "target_name": "echo", "owner": "alice", **fields}
    return ApiConversationRoute(
        route_name=route_name,
        door="api:conversations-messages",
        callback_url="https://example.com/cb",
        callback_secret="sec-1",
        **given,
    )


def _hold(routes: RoutingRowsManager, *held: ConversationRoute) -> None:
    routes.rows.update({route.route_name: route for route in held})


def test_the_platform_registers_the_kind_under_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(places, "_KINDS", {})
    register_platform_conversion_place_kinds()
    registered = conversion_place_kind("routes")
    assert registered is not None
    assert registered.save_name_argument == "route_name"


def test_the_kind_is_the_route_s_with_its_own_list_and_save(kind: ConversionPlaceKind) -> None:
    assert kind.kind is ROUTE_KIND
    assert kind.list_operation is ops.list_conversation_routes
    assert kind.save_operation is ops.create_conversation_route
    assert kind.save_name_argument == "route_name"


async def test_every_route_is_listed_with_its_lines_and_what_it_hands_its_files_to(
    routes: RoutingRowsManager, kind: ConversionPlaceKind
) -> None:
    _hold(
        routes,
        _api_route("to-tool", conversions=[_LINE]),
        _api_route("to-model", target_name="ask"),
        _api_route("to-agent", target_kind="agent", target_name="relay"),
        # An agent template may bear the model call's name.
        _api_route("to-agent-ask", target_kind="agent", target_name="ask"),
        _api_route("to-session", target_kind="session", target_name="s-1"),
    )

    listed = await kind.list_in_reach()

    assert [(place.name, list(place.conversions), place.target) for place in listed] == [
        ("to-tool", [_LINE], "tool"),
        ("to-model", [], "model"),
        ("to-agent", [], "agent"),
        ("to-agent-ask", [], "agent"),
        ("to-session", [], "session"),
    ]


async def test_the_list_holds_the_caller_s_routes_and_the_enabled_ones_shared_with_them(
    routes: RoutingRowsManager, kind: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    shared = {"owner": "bob", "visibility": "shared", "shared_with": ["alice"]}
    _hold(
        routes,
        _api_route("own"),
        _api_route("own-disabled", enabled=False),
        _api_route("shared", **shared),
        _api_route("shared-disabled", **shared, enabled=False),
        _api_route("private", owner="bob"),
    )

    with bound_caller_identity("alice"):
        listed = await kind.list_in_reach()

    assert [(place.name, place.ownership.owner) for place in listed] == [
        ("own", "alice"),
        ("own-disabled", "alice"),
        ("shared", "bob"),
    ]


async def test_no_route_is_listed_where_the_deployment_serves_no_conversations(
    kind: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_operations_manager(monkeypatch, lambda: InMemoryConversationsManager(ConversationsSettings()))
    assert list(await kind.list_in_reach()) == []


async def test_a_stored_route_that_cannot_be_read_fails_the_list(
    routes: RoutingRowsManager, kind: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def one_unreadable() -> tuple[dict[str, ConversationRoute], int]:
        return {}, 1

    monkeypatch.setattr(routes, "list_routes", one_unreadable)
    with pytest.raises(RuntimeError, match=r"^1 stored conversation route\(s\) could not be read$"):
        await kind.list_in_reach()


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param(_api_route("line", conversions=[_LINE]), id="an api route keeps its callback secret"),
        pytest.param(
            ChannelConversationRoute(
                route_name="line",
                door="channel:acme",
                target_kind="tool",
                target_name="echo",
                connection_id="c-1",
                our_identity="+15550001111",
                owner="alice",
                conversions=[_LINE],
            ),
            id="a channel route keeps its connection",
        ),
    ],
)
@pytest.mark.parametrize("lines", [[_OTHER_LINE], []])
async def test_the_save_writes_the_lines_and_nothing_else(
    routes: RoutingRowsManager, kind: ConversionPlaceKind, stored: ConversationRoute, lines: list[ConversionLine]
) -> None:
    _hold(routes, stored)

    written = await kind.write_lines("line", lines)

    after = routes.rows["line"]
    assert after.conversions == lines
    assert after.model_dump(exclude={"conversions"}) == stored.model_dump(exclude={"conversions"})
    assert written == ConversionPlaceRecord(name="line", ownership=after, conversions=lines, target="tool")


async def test_the_save_refuses_a_shared_route_and_an_unknown_name_alike_and_writes_nothing(
    routes: RoutingRowsManager, kind: ConversionPlaceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    shared = _api_route("shared", owner="bob", visibility="shared", shared_with=["alice"])
    _hold(routes, shared)

    with bound_caller_identity("alice"):
        for name in ("shared", "unknown"):
            with pytest.raises(RecordOutOfReachError) as refused:
                await kind.write_lines(name, [_LINE])
            assert str(refused.value) == str(RecordOutOfReachError(ROUTE_KIND, name))

    assert routes.rows == {"shared": shared}
