"""Whether a named principal reads the conversation route of an identity, asked as a channel asks it."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute

from tai42_skeleton.conversations import cache as conversations_cache

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import every_role_reads_every_feature

pytestmark = pytest.mark.usefixtures("process_app_bound")

CHANNEL = "chat-line"


def _route(identity: str, **ownership: Any) -> ChannelConversationRoute:
    return ChannelConversationRoute(
        route_name=f"route-{identity}",
        door=f"channel:{CHANNEL}",
        target_kind="agent",
        target_name="assistant",
        runs_as="svc",
        runs_as_fingerprint="fp-1",
        our_identity=identity,
        **ownership,
    )


class _Routes:
    """Alice's own route, and three of bob's: one shared with alice, one private, one shared but disabled."""

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        shared = {"visibility": "shared", "shared_with": ["alice"]}
        routes = [
            _route("own", owner="alice"),
            _route("shared", owner="bob", **shared),
            _route("private", owner="bob"),
            _route("disabled", owner="bob", enabled=False, **shared),
        ]
        return {route.route_name: route for route in routes}, 0


@pytest.fixture(autouse=True)
def routing_table(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", _Routes)


@pytest.mark.parametrize(
    ("identity", "reads"),
    [("own", True), ("shared", True), ("private", False), ("disabled", False), ("unbound", False), ("  own ", True)],
)
async def test_a_principal_reads_its_own_route_and_an_enabled_one_shared_with_it(identity: str, reads: bool) -> None:
    with bound_caller_identity("bob"):
        assert await tai42_app.conversations.reads_route(CHANNEL, identity, principal="alice") is reads


async def test_a_route_of_another_channel_is_not_read() -> None:
    assert await tai42_app.conversations.reads_route("relay", "own", principal="alice") is False
