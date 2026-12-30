"""The identity a ``notify_user`` channel send goes from.

A notification sent on the channel of the conversation the running turn answers, to that
conversation's participant, goes from the route's identity, exactly as the turn's reply and an
ask to the participant do. Any other notification (outside a conversation turn, to another
address) carries none, and the channel resolves its own addressing as before. The in-app feed
record and the channel-less sink are untouched by it.

The channel here has no default identity: without one it reads the identity out of a composite
``"<identity>:<address>"`` recipient and refuses a bare address, so a send that loses the
conversation's identity cannot reach the participant.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    ChannelAddress,
    ChannelAddressError,
    ChannelDelivery,
    ChannelNotification,
    SendOutcome,
)
from tai42_contract.interactions import DeliveryAddress
from tai42_contract.states.models import StateContext
from tai42_contract.tools import RunDelivery, run_delivery

from tai42_skeleton.app.instance import app
from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.conversations.turn.completion_delivery import DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.conversations.turn.errors import CompletionDeliveryError
from tai42_skeleton.states.context import state_context

from .._fakes.addressing_channels import AddressingChannel
from .._fakes.principal_rows import principal_rows
from .conftest import LuaEnv, _channel_route, send_records

# Every ``notify_user`` send also writes the in-app notifications feed.
pytestmark = pytest.mark.usefixtures("sink_redis")

_CHANNEL = "web"
_ROUTE_IDENTITY = "site-a"
_PARTICIPANT = "vis-0123456789ab"
_ROUTE = _channel_route(our_identity=_ROUTE_IDENTITY, channel=_CHANNEL)


class _CompositeAddressChannel(AddressingChannel):
    """A channel that sends from the identity a send names, or from one its recipient carries."""

    def __init__(self) -> None:
        self.sends: list[ChannelNotification] = []

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        if recipient is None:
            raise ChannelAddressError("no recipient requested")
        if sender_identity is not None:
            return ChannelAddress(our_identity=sender_identity, address=recipient)
        identity, separator, address = recipient.rpartition(":")
        if not separator or not identity or not address:
            raise ChannelAddressError(f"recipient must be '<identity>:<address>', got {recipient!r}")
        return ChannelAddress(our_identity=identity, address=address)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        raise NotImplementedError

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        outcome = self.outcome(notification, ["out-1"])
        self.sends.append(notification)
        return outcome


@pytest.fixture(autouse=True)
def grace_confirms(monkeypatch):
    """Drop the grace confirmation a completed send schedules instead of running it."""
    monkeypatch.setattr(delivery_module, "_spawn", lambda coro: coro.close())


@pytest.fixture(autouse=True)
def principals(monkeypatch):
    """The principal a notification is addressed to."""
    principal_rows(monkeypatch, {"alice": "human"})


@pytest.fixture
def line(lua_env: LuaEnv):
    """The channel the conversation route runs on, registered under the route's channel name."""
    channel = _CompositeAddressChannel()
    app._channel_registry.reset()
    with tai42_app.bound(app):
        tai42_app.channels.register(_CHANNEL, channel)
        yield channel
    app._channel_registry.reset()


@contextmanager
def _turn() -> Iterator[None]:
    """What a conversation's tool turn binds for its run: the participant's thread and the completion address."""
    context = StateContext(
        door=_ROUTE.door,
        candidates=None,
        thread=route_thread_id(_ROUTE.route_name, _PARTICIPANT),
        turn_id="turn-1",
    )
    binding = {"route_name": _channel_route().route_name, "client_address": _PARTICIPANT, "message_id": "turn-1"}
    address = DeliveryAddress(tool=DELIVER_TOOL_COMPLETION_NAME, context=binding)
    with state_context(context), run_delivery(RunDelivery("rd-turn", address)):
        yield


async def test_a_notification_to_the_turns_participant_reaches_them_from_the_routes_identity(lua_env, line):
    await lua_env.manager.put_route(_ROUTE)

    with _turn():
        assert await notify_user(ChannelNotification(message="hello", recipient=_PARTICIPANT), channel=_CHANNEL) == [
            "out-1"
        ]

    [sent] = line.sends
    assert sent.sender_identity == _ROUTE_IDENTITY
    assert sent.recipient == _PARTICIPANT
    [record] = await send_records(lua_env)
    assert record.our_identity == _ROUTE_IDENTITY
    assert record.thread_id == route_thread_id(_ROUTE.route_name, _PARTICIPANT)


async def test_a_notification_to_another_address_in_the_turn_keeps_its_own_addressing(lua_env, line):
    await lua_env.manager.put_route(_ROUTE)

    with _turn():
        await notify_user(ChannelNotification(message="hello", recipient="site-b:vis-other"), channel=_CHANNEL)

    [sent] = line.sends
    assert sent.sender_identity is None
    assert sent.recipient == "site-b:vis-other"


async def test_a_notification_outside_any_conversation_turn_keeps_its_own_addressing(lua_env, line):
    await lua_env.manager.put_route(_ROUTE)

    with run_delivery(RunDelivery("rd-plain", None)):
        await notify_user(
            ChannelNotification(message="hello", recipient=f"{_ROUTE_IDENTITY}:{_PARTICIPANT}"), channel=_CHANNEL
        )

    [sent] = line.sends
    assert sent.sender_identity is None


async def test_an_audience_addressed_notification_to_the_participant_records_the_same_feed_entry(lua_env, line):
    await lua_env.manager.put_route(_ROUTE)

    with _turn():
        await notify_user(
            ChannelNotification(message="hello", recipient=_PARTICIPANT), channel=_CHANNEL, audience="alice"
        )

    [sent] = line.sends
    assert sent.sender_identity == _ROUTE_IDENTITY
    [entry] = await notifications_sink.read_notifications("alice", deployment_wide=False)
    assert entry["message"] == "hello"
    assert entry["recipient"] == _PARTICIPANT
    assert "sender_identity" not in entry


async def test_a_feed_only_notification_in_a_turn_records_without_reading_the_conversation(lua_env):
    # No route is stored: a channel send would raise resolving the turn's conversation, the
    # in-app feed write never reads it.
    with _turn():
        assert await notify_user(ChannelNotification(message="hello"), audience="alice") == []

    [entry] = await notifications_sink.read_notifications("alice", deployment_wide=False)
    assert entry["message"] == "hello"


async def test_a_notification_in_a_turn_whose_route_is_gone_raises(lua_env, line):
    with _turn(), pytest.raises(CompletionDeliveryError, match="no longer exists"):
        await notify_user(ChannelNotification(message="hello", recipient=_PARTICIPANT), channel=_CHANNEL)

    assert line.sends == []
