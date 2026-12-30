"""The operator send (turn seam): a message minted already ``answered`` with
``origin="operator"`` and handed to the delivery machine — sent from the route identity, no turn run.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from tai42_contract.channels import NOTIFICATION_MESSAGE_MAX_CHARS, ReplyOption
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import mode as mode_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.caps import ThreadBusyError
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import operator_send
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.utils import redis_lease as redis_lease_module

from .._fakes.ownership_check import admit_every_use
from .conftest import (
    FakeChannel,
    FakeManager,
    _all_record_ids,
    _channel_route,
    _fake_bind,
    _FakeApp,
    _settle,
    _store,
    hold_thread_turn,
)
from .fake_record_redis import FakeRecordRedis
from .pairing_harness import seed_target_config


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    for module in (records_module, ledger_module, mode_module, redis_lease_module, target_config_module):
        monkeypatch.setattr(module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)
    fake.seed_route("line")
    return fake


def _wire(monkeypatch, manager: FakeManager, channel: FakeChannel) -> None:
    for module in (delivery_module, cache_module):
        monkeypatch.setattr(module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))


async def test_operator_send_creates_and_delivers(env, monkeypatch):
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="on it",
        operator_principal="op-1",
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.origin == "operator"
    assert record.answer_status == "answered"
    assert record.answer == "on it"
    assert record.inbound_text == ""
    assert record.caller_principal == "op-1"
    # Delivered from the ROUTE identity to the client address.
    assert channel.sends[0].sender_identity == "+15550001111"
    assert channel.sends[0].recipient == "+15550002222"
    assert channel.sends[0].message == "on it"
    assert record.delivery_status is DeliveryStatus.DELIVERED


class RichFakeChannel(FakeChannel):
    """A channel that advertises the richer-send capabilities, so the delivery machine sends
    an operator part's media/template/options instead of refusing them as unrenderable."""

    supports_media_notifications = True
    supports_template_notifications = True
    supports_interactive_notifications = True
    supports_location_notifications = True
    supports_form_notifications = True


async def test_operator_send_with_media_stores_a_rich_part_and_delivers_it(env, monkeypatch):
    from tai42_contract.channels import ReplyOption
    from tai42_contract.interactions import MediaItem, MediaKind

    channel = RichFakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    item = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/receipt.png", caption="receipt")
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="here you go",
        operator_principal="op-1",
        media=[item],
        options=[ReplyOption(text="Thanks")],
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    # The joined text is kept for every plain-text reader; the rich part carries the
    # media/options the delivery machine sends alongside it.
    assert record.answer == "here you go"
    assert record.answer_parts is not None
    assert record.answer_parts[0].message == "here you go"
    assert record.answer_parts[0].media == [item]
    assert record.answer_parts[0].options == [ReplyOption(text="Thanks")]
    # The delivered notification carries the operator's media/options (final chunk of the part).
    assert channel.sends[0].message == "here you go"
    assert channel.sends[0].media == [item]
    assert channel.sends[0].options == [ReplyOption(text="Thanks")]
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_operator_send_with_full_vocabulary_stores_a_rich_part_and_delivers_it(env, monkeypatch):
    # Full parity with the turn answer path: an operator send carrying location/sections/
    # header/footer stores ONE rich AnswerPart and the delivery machine hands the whole
    # vocabulary to the channel on the part's final chunk.
    from tai42_contract.channels import OptionSection, ReplyOption
    from tai42_contract.interactions import MediaItem, MediaKind

    channel = RichFakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    section = OptionSection(title="Pick", rows=[ReplyOption(text="Item A")])
    header = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/banner.png")
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="a titled card",
        operator_principal="op-1",
        sections=[section],
        header=header,
        footer="powered by us",
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_parts is not None
    assert record.answer_parts[0].sections == [section]
    assert record.answer_parts[0].header == header
    assert record.answer_parts[0].footer == "powered by us"
    # The delivered notification carries the operator's sectioned card (final chunk of the part).
    assert channel.sends[0].sections == [section]
    assert channel.sends[0].header == header
    assert channel.sends[0].footer == "powered by us"
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_operator_send_with_location_stores_a_rich_part_and_delivers_it(env, monkeypatch):
    from tai42_contract.interactions import LocationElement

    channel = RichFakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    location = LocationElement(latitude=51.5, longitude=-0.12, name="HQ")
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="we are here",
        operator_principal="op-1",
        location=location,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_parts is not None
    assert record.answer_parts[0].location == location
    assert channel.sends[0].location == location
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_operator_send_location_to_incapable_channel_fails_the_record(env, monkeypatch):
    # The delivery machine's capability gate holds for an operator location send: a channel that
    # does not advertise supports_location_notifications never receives the part — the record
    # fails loudly instead of the location silently dropping.
    from tai42_contract.interactions import LocationElement

    channel = FakeChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)

    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="we are here",
        operator_principal="op-1",
        location=LocationElement(latitude=51.5, longitude=-0.12),
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


async def test_operator_send_with_template_stores_a_rich_part_and_delivers_it(env, monkeypatch):
    from tai42_contract.channels import ChannelTemplate

    channel = RichFakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    template = ChannelTemplate(name="status_update", language="en_US", parameters={"body": ["A-42"]})
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="your update is ready",
        operator_principal="op-1",
        template=template,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "your update is ready"
    assert record.answer_parts is not None
    assert record.answer_parts[0].template == template
    # The delivered notification carries the operator's template (final chunk of the part).
    assert channel.sends[0].message == "your update is ready"
    assert channel.sends[0].template == template
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_operator_send_with_schema_stores_a_rich_part_and_delivers_it(env, monkeypatch):
    # An operator's ask-less form send: the schema rides one rich AnswerPart and the
    # delivery machine hands it to the channel on the part's final chunk.
    channel = RichFakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)

    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="fill this in",
        operator_principal="op-1",
        schema=schema,
        time_zone="Europe/Paris",
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "fill this in"
    assert record.answer_parts is not None
    assert record.answer_parts[0].schema == schema
    # The delivered notification carries the operator's schema (final chunk of the part).
    assert channel.sends[0].message == "fill this in"
    assert channel.sends[0].schema == schema
    assert record.answer_parts[0].time_zone == channel.sends[0].time_zone == "Europe/Paris"
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_operator_send_schema_to_incapable_channel_fails_the_record(env, monkeypatch):
    # The delivery machine's capability gate holds for an operator form send exactly as for
    # a produced answer: a channel that does not advertise supports_form_notifications never
    # receives the part — the record fails loudly instead of the schema silently dropping.
    channel = FakeChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)

    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="fill this in",
        operator_principal="op-1",
        schema={"type": "object", "properties": {"name": {"type": "string"}}},
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


async def test_operator_send_schema_outside_the_channel_subset_fails_the_record(env, monkeypatch):
    # A form-capable channel still holds an operator form part to the channel subset at the send
    # admission: a schema it cannot draw fails the record before any send, and an operator send
    # earns no participant notice.
    channel = RichFakeChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)

    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="fill this in",
        operator_principal="op-1",
        schema={"type": "object", "properties": {"address": {"type": "object"}}},
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


class _TemplateCheckingChannel(RichFakeChannel):
    """A template-capable channel whose ``validate_template`` refuses a ``reject`` parameter."""

    def validate_template(self, template) -> None:
        if template.parameters and "reject" in template.parameters:
            raise ValueError("template parameter 'reject' has no slot on this channel")


async def test_operator_send_template_the_channel_cannot_map_fails_the_record(env, monkeypatch):
    # The channel's own template hook holds for an operator template send at the send admission:
    # parameters it refuses fail the record before any send, with no participant notice.
    from tai42_contract.channels import ChannelTemplate

    channel = _TemplateCheckingChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)

    template = ChannelTemplate(name="status_update", language="en_US", parameters={"reject": True})
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="your update is ready",
        operator_principal="op-1",
        template=template,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


async def test_operator_send_template_to_incapable_channel_fails_the_record(env, monkeypatch):
    # The delivery machine's capability gate holds for an operator template send exactly as
    # for a produced answer: a channel that does not advertise
    # supports_template_notifications never receives the part — the record fails loudly
    # instead of the template silently dropping.
    from tai42_contract.channels import ChannelTemplate

    channel = FakeChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)

    template = ChannelTemplate(name="status_update", language="en_US", parameters={"body": ["A-42"]})
    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="your update is ready",
        operator_principal="op-1",
        template=template,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


async def test_operator_send_plain_text_carries_no_parts(env, monkeypatch):
    # A text-only operator send stays byte-parity with the pre-rich path: no answer_parts.
    channel = FakeChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)

    message_id = await operator_send(
        route=route,
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text="just text",
        operator_principal="op-1",
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "just text"
    assert record.answer_parts is None


@in_virtual_time
async def test_operator_send_waits_behind_an_in_flight_turn(env, monkeypatch):
    # A turn holds the thread's per-thread FIFO lock; the operator send takes the SAME lock, so
    # its record write cannot interleave the in-flight turn — it lands only once the turn releases
    # the thread.
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    thread_id = "bridge:line:+15550002222"

    caps = caps_module.get_turn_caps()
    holding = asyncio.Event()
    release = asyncio.Event()

    holder = asyncio.create_task(hold_thread_turn(caps, thread_id, holding, release))
    await asyncio.wait_for(holding.wait(), WAIT_TIMEOUT_S)

    send = asyncio.create_task(
        operator_send(
            route=route,
            thread_id=thread_id,
            client_address="+15550002222",
            text="on it",
            operator_principal="op-1",
        )
    )
    # While the turn holds the thread, the send is blocked before its write: nothing written.
    await asyncio.sleep(0.05)
    assert not send.done()
    assert channel.sends == []

    # The turn finishes and releases the thread; only now does the operator write proceed.
    release.set()
    await holder
    message_id = await send
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.origin == "operator"
    assert channel.sends[0].message == "on it"


async def test_operator_send_refuses_503_when_a_foreign_worker_holds_the_lease(env, monkeypatch):
    # A sibling worker holds the thread's cross-worker lease. Operator send is a live-caller sync
    # door, so its bounded acquisition refuses with the loud, retriable ThreadBusyError (a 503)
    # rather than blocking the caller unbounded behind the other worker's — possibly HITL-paused —
    # turn. Nothing is written and the foreign lease is untouched.
    monkeypatch.setenv("CONVERSATIONS_SYNC_DOOR_WAIT_SECONDS", "0.1")
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    route = _channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    thread_id = "bridge:line:+15550002222"

    key = ConversationsSettings().keyspace.thread_lease_key(thread_id)
    await env.set(key, "foreign-token", px=120_000, nx=True)

    with pytest.raises(ThreadBusyError, match="busy with an in-flight turn"):
        await operator_send(
            route=route,
            thread_id=thread_id,
            client_address="+15550002222",
            text="on it",
            operator_principal="op-1",
        )
    await _settle()

    assert channel.sends == []
    assert env._strings.get(key) == "foreign-token"


_CODE = "LINK-ABCD1234"


def _multichannel_line(env: FakeRecordRedis, *, on: bool = True) -> None:
    seed_target_config(env, target_kind="agent", target_name="echo", multichannel=on)


async def _operator_text(text: str, **rich) -> str:
    return await operator_send(
        route=_channel_route(),
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        text=text,
        operator_principal="op-1",
        **rich,
    )


@pytest.mark.parametrize("multichannel", [True, False])
@pytest.mark.parametrize("rich", [{}, {"options": [ReplyOption(text="ok", id="1")]}])
async def test_an_operators_code_is_stored_masked_on_a_multichannel_target_alone(env, monkeypatch, rich, multichannel):
    _multichannel_line(env, on=multichannel)
    channel = RichFakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    message_id = await _operator_text(f"send {_CODE}", **rich)
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.multichannel is multichannel
    assert record.answer == (f"send {PAIR_CODE_MASK}" if multichannel else f"send {_CODE}")
    assert (record.answer_parts is None) is (not multichannel and not rich)
    assert (_CODE in json.dumps(record.view())) is not multichannel
    assert [sent.message for sent in channel.sends] == [f"send {_CODE}"]


@pytest.mark.usefixtures("delivery_spawns_closed")
async def test_an_operators_text_over_a_parts_cap_is_refused_only_where_it_is_masked(env, monkeypatch):
    _multichannel_line(env)
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())
    long = "a" * NOTIFICATION_MESSAGE_MAX_CHARS

    with pytest.raises(ValueError, match="message"):
        await _operator_text(f"{long} {_CODE}")
    assert await _all_record_ids(_store()) == []

    record = await _store().get_record(await _operator_text(f"{long} more"))
    assert record is not None
    assert (record.answer, record.answer_parts) == (f"{long} more", None)
