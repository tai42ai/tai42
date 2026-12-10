"""The identity an ask's channel delivery goes from.

An ask delivered into the conversation the running turn answers — the conversation's channel and
participant — goes from the route's identity, exactly as the turn's reply does: the delivery
frame, the pre-send address that places the ask's send record and the stored question all carry
it. Any other ask (outside a conversation turn, to another address, on another channel) carries
none, so the channel resolves its own default identity as before.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDelivery, ChannelNotification, SendOutcome
from tai42_contract.interactions import DeliveryAddress, InteractionResponse
from tai42_contract.tools import RunDelivery, run_delivery
from tests._helpers import AddressingChannel, await_add_event

from tai42_skeleton.app.instance import app
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.conversations.turn.completion_delivery import COMPLETION_TOOL_NAME, DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.conversations.turn.errors import CompletionDeliveryError
from tai42_skeleton.interactions import InteractionStore, ask
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.settings import InteractionsSettings

from .._helpers import set_public_base_url
from .conftest import LuaEnv, _channel_route

_CHANNEL = "twilio"
_ROUTE_IDENTITY = "+15550001111"
_DEFAULT_IDENTITY = "+15550009999"
_PARTICIPANT = "+15550002222"


class _CapturingChannel(AddressingChannel):
    """Records each delivery and the question stored for it when it is handed over."""

    default_identity = _DEFAULT_IDENTITY

    def __init__(self, interactions: Any) -> None:
        self.interactions = interactions
        self.delivered: list[ChannelDelivery] = []
        self.stored_identities: list[str | None] = []

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.delivered.append(delivery)
        state = await self.interactions.store.get_state(self.interactions.fake, delivery.interaction_id)
        assert state is not None
        self.stored_identities.append(state.request.sender_identity)
        return self.outcome(delivery, ["ask-1"])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        raise NotImplementedError


@pytest.fixture
def interactions(monkeypatch, fake_redis, fake_client_ctx):
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    return SimpleNamespace(settings=settings, store=InteractionStore(settings.key_prefix), fake=fake_redis)


@pytest.fixture
def line(interactions, lua_env: LuaEnv):
    """The channel the conversation route runs on, registered under the route's channel name."""
    channel = _CapturingChannel(interactions)
    app._channel_registry.reset()
    with tai42_app.bound(app):
        tai42_app.channels.register(_CHANNEL, channel)
        yield channel
    app._channel_registry.reset()


def _turn(completion_tool: str = COMPLETION_TOOL_NAME, participant: str = _PARTICIPANT) -> Any:
    """The run delivery a conversation turn of the route binds, for the participant's thread."""
    address = DeliveryAddress(
        tool=completion_tool,
        context={"message_id": "turn-1"},
        thread_id=route_thread_id(_channel_route().route_name, participant),
    )
    return run_delivery(RunDelivery("rd-turn", address))


async def _answer_when_asked(interactions) -> None:
    interaction_id, group_id = await await_add_event(interactions.fake, interactions.store)
    response = InteractionResponse(
        interaction_id=interaction_id, answer="yes", answered_by="alice", answered_at=datetime.now(UTC)
    )
    assert await interactions.store.record_answer(interactions.fake, response, group_id, reply_ttl=60) is True


async def _ask_answered(interactions, channel: str, recipient: str) -> None:
    answerer = asyncio.create_task(_answer_when_asked(interactions))
    await ask("proceed?", channel=channel, recipient=recipient, timeout=5)
    await answerer


async def _ask_record_identity(lua_env: LuaEnv, interaction_id: str) -> tuple[str | None, str]:
    message_id = await lua_env.redis.get(lua_env.store.settings.keyspace.ask_send_key(interaction_id))
    assert message_id is not None
    record = await lua_env.store.get_record(message_id)
    assert record is not None
    return record.our_identity, record.thread_id


@pytest.mark.parametrize("completion_tool", [COMPLETION_TOOL_NAME, DELIVER_TOOL_COMPLETION_NAME])
async def test_an_ask_to_the_turns_participant_goes_from_the_routes_identity(
    interactions, lua_env, line, completion_tool
):
    await lua_env.manager.put_route(_channel_route(our_identity=_ROUTE_IDENTITY))

    with _turn(completion_tool):
        await _ask_answered(interactions, _CHANNEL, _PARTICIPANT)

    [delivery] = line.delivered
    assert delivery.sender_identity == _ROUTE_IDENTITY
    assert delivery.recipient == _PARTICIPANT
    assert line.stored_identities == [_ROUTE_IDENTITY]
    our_identity, thread_id = await _ask_record_identity(lua_env, delivery.interaction_id)
    assert our_identity == _ROUTE_IDENTITY
    assert thread_id == route_thread_id(_channel_route().route_name, _PARTICIPANT)


async def test_an_ask_to_another_address_in_the_turn_goes_from_the_channels_default(interactions, lua_env, line):
    await lua_env.manager.put_route(_channel_route(our_identity=_ROUTE_IDENTITY))

    with _turn():
        await _ask_answered(interactions, _CHANNEL, "+15550003333")

    [delivery] = line.delivered
    assert delivery.sender_identity is None
    assert line.stored_identities == [None]


async def test_an_ask_outside_any_conversation_turn_goes_from_the_channels_default(interactions, lua_env, line):
    await lua_env.manager.put_route(_channel_route(our_identity=_ROUTE_IDENTITY))

    with run_delivery(RunDelivery("rd-plain", None)):
        await _ask_answered(interactions, _CHANNEL, _PARTICIPANT)

    [delivery] = line.delivered
    assert delivery.sender_identity is None
    assert line.stored_identities == [None]


async def test_an_ask_in_a_turn_whose_route_is_gone_raises(interactions, lua_env, line):
    with _turn(), pytest.raises(CompletionDeliveryError, match="no longer exists"):
        await ask("proceed?", channel=_CHANNEL, recipient=_PARTICIPANT, timeout=5)

    assert line.delivered == []
