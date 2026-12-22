"""Tier 2 of the send-outcome monitoring layer: the send-receipt index.

Covers the ``provider_message_id -> {trace_id, span_id}`` index write, the webhook hit
path posting a ``delivery_receipt`` event back onto the originating trace (delivered vs failed
level, nested under the send span), the unknown-id miss staying benign, the
store-unconfigured no-op, and TTL expiry dropping the entry.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.channels import ChannelNotification, SendOutcome
from tai42_contract.conversations import DeliveryReceipt
from tai42_contract.monitoring import MonitoringLevel
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.channels import send_receipts
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.channels.settings import ChannelsSettings

from .._fakes.addressing_channels import NotifyRecordingChannel
from .._fakes.interactions_redis import FakeRedis
from .._fakes.recording_monitoring import RecordingMonitoring
from ..conversations.conftest import LuaEnv, _channel_route, lua_env


@pytest.fixture
def kv(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    fake = FakeRedis()

    _ctx = client_ctx_yielding(fake)

    settings = SimpleNamespace(redis=None, key_prefix="interactions:")
    monkeypatch.setattr(send_receipts, "client_ctx", _ctx)
    monkeypatch.setattr(send_receipts, "interactions_settings", lambda: settings)
    monkeypatch.setattr(
        send_receipts, "channels_settings", lambda: ChannelsSettings(send_receipt_index_ttl_seconds=100)
    )
    monkeypatch.setattr(send_receipts, "interactions_store_configured", lambda: True)
    return fake


async def test_index_write_then_delivered_receipt_posts_event(
    kv: FakeRedis, recording_monitoring: RecordingMonitoring
) -> None:
    await send_receipts.index_send("whatsapp", ["wamid-1"], trace_id="trace-1", span_id="span-1")

    hit = await send_receipts.record_send_receipt("whatsapp", "wamid-1", DeliveryReceipt.DELIVERED)

    assert hit is True
    (event,) = recording_monitoring.writer.events
    assert event["name"] == "delivery_receipt"
    assert event["level"] is MonitoringLevel.DEFAULT
    # Explicit trace context (the webhook is detached) nested under the send span.
    assert event["trace_context"].trace_id == "trace-1"
    assert event["trace_context"].parent_span_id == "span-1"
    assert event["input"] == {"provider_message_id": "wamid-1", "status": "delivered", "errors": None}


async def test_failed_receipt_posts_error_level_event(kv: FakeRedis, recording_monitoring: RecordingMonitoring) -> None:
    await send_receipts.index_send("whatsapp", ["wamid-2"], trace_id="trace-9", span_id="span-9")

    hit = await send_receipts.record_send_receipt(
        "whatsapp", "wamid-2", DeliveryReceipt.FAILED, errors=[{"code": 131026}]
    )

    assert hit is True
    (event,) = recording_monitoring.writer.events
    assert event["level"] is MonitoringLevel.ERROR
    assert event["input"] == {
        "provider_message_id": "wamid-2",
        "status": "failed",
        "errors": [{"code": 131026}],
    }


async def test_index_read_error_resolves_to_a_benign_miss(
    kv: FakeRedis, recording_monitoring: RecordingMonitoring, caplog: pytest.LogCaptureFixture
) -> None:
    # A monitoring-store (interactions Redis) outage on the index READ must never break
    # receipt ingestion: this seam runs in the webhook's ``except LookupError`` fallback, so
    # a raised error would 500 an otherwise-healthy delivery-status webhook. The read is
    # caught-and-logged and resolves to a benign miss (False), emitting no event.
    async def _boom(key: str) -> str | None:
        raise ConnectionError("interactions redis down")

    kv.get = _boom  # type: ignore[method-assign]

    with caplog.at_level("WARNING"):
        hit = await send_receipts.record_send_receipt("whatsapp", "wamid-x", DeliveryReceipt.DELIVERED)

    assert hit is False
    assert recording_monitoring.writer.events == []
    assert any("index read failed" in record.message for record in caplog.records)


async def test_unknown_id_is_benign_no_event(kv: FakeRedis, recording_monitoring: RecordingMonitoring) -> None:
    hit = await send_receipts.record_send_receipt("whatsapp", "never-sent", DeliveryReceipt.DELIVERED)

    assert hit is False
    assert recording_monitoring.writer.events == []


async def test_unconfigured_store_is_a_no_op(
    monkeypatch: pytest.MonkeyPatch, recording_monitoring: RecordingMonitoring
) -> None:
    monkeypatch.setattr(send_receipts, "interactions_store_configured", lambda: False)

    # Neither the write nor the lookup touches Redis when the store is unconfigured.
    await send_receipts.index_send("whatsapp", ["wamid-3"], trace_id="t", span_id="s")
    hit = await send_receipts.record_send_receipt("whatsapp", "wamid-3", DeliveryReceipt.DELIVERED)

    assert hit is False
    assert recording_monitoring.writer.events == []


async def test_empty_id_list_writes_nothing(kv: FakeRedis, recording_monitoring: RecordingMonitoring) -> None:
    # A channel that exposes no correlatable id indexes nothing.
    await send_receipts.index_send("whatsapp", [], trace_id="t", span_id="s")

    assert await send_receipts.record_send_receipt("whatsapp", "anything", DeliveryReceipt.DELIVERED) is False


async def test_ttl_expiry_drops_the_index_entry(kv: FakeRedis, recording_monitoring: RecordingMonitoring) -> None:
    await send_receipts.index_send("whatsapp", ["wamid-4"], trace_id="t", span_id="s")

    # Past the index TTL (100s), the entry is gone and a late receipt no longer correlates.
    kv.advance(101)

    hit = await send_receipts.record_send_receipt("whatsapp", "wamid-4", DeliveryReceipt.DELIVERED)
    assert hit is False
    assert recording_monitoring.writer.events == []


class _EarlyReceiptChannel(NotifyRecordingChannel):
    """A receipt channel whose provider reports its one message FAILED before the send returns."""

    confirms_delivery_by_receipt = True

    def __init__(self, conversations: LuaEnv) -> None:
        super().__init__(["wamid-1"])
        self._store = conversations.store

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        await self._store.signal_receipt("twilio", "wamid-1", DeliveryReceipt.FAILED, errors=[{"code": 131026}])
        return await super().notify(notification)


@pytest.mark.usefixtures(lua_env.__name__)
@pytest.mark.parametrize("routed", [True, False])
async def test_an_early_failed_receipt_for_a_notify_user_send_reaches_its_trace(
    routed: bool,
    lua_env: LuaEnv,
    sink_redis: FakeRedis,
    recording_monitoring: RecordingMonitoring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if routed:
        await lua_env.manager.put_route(_channel_route())
    recording_monitoring.writer.active_trace_id = "trace-1"
    recording_monitoring.writer.next_span_id = "span-7"
    channel = _EarlyReceiptChannel(lua_env)
    monkeypatch.setattr(notify_module, "resolve_channel", lambda name: channel)

    await notify_user(ChannelNotification(message="news", recipient="+15550002222"), channel="twilio")

    (event,) = recording_monitoring.writer.events
    assert event["name"] == "delivery_receipt"
    assert event["level"] is MonitoringLevel.ERROR
    assert event["trace_context"].trace_id == "trace-1"
    assert event["trace_context"].parent_span_id == "span-7"
    assert event["input"] == {"provider_message_id": "wamid-1", "status": "failed", "errors": [{"code": 131026}]}


@pytest.mark.usefixtures(lua_env.__name__)
async def test_an_early_receipt_that_cannot_be_read_never_fails_the_accepted_send(
    lua_env: LuaEnv,
    sink_redis: FakeRedis,
    recording_monitoring: RecordingMonitoring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    channel = _EarlyReceiptChannel(lua_env)
    monkeypatch.setattr(notify_module, "resolve_channel", lambda name: channel)

    async def _down(_ids: list) -> list:
        raise ConnectionError("conversations redis down")

    monkeypatch.setattr(lua_env.store, "receipt_flags", _down)

    with caplog.at_level("WARNING"):
        sent = await notify_user(ChannelNotification(message="news", recipient="+15550002222"), channel="twilio")

    assert sent == ["wamid-1"]
    assert recording_monitoring.writer.events == []
    assert any("wamid-1" in message and "early delivery receipt" in message for message in caplog.messages)


async def test_a_receipt_channel_with_no_conversations_store_sends_and_warns_of_nothing(
    sink_redis: FakeRedis,
    recording_monitoring: RecordingMonitoring,
    kv: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    channel = NotifyRecordingChannel(["wamid-1"])
    monkeypatch.setattr(channel, "confirms_delivery_by_receipt", True, raising=False)
    monkeypatch.setattr(notify_module, "resolve_channel", lambda name: channel)

    with caplog.at_level("WARNING", logger=notify_module.logger.name):
        sent = await notify_user(ChannelNotification(message="news", recipient="+15550002222"), channel="twilio")

    assert sent == ["wamid-1"]
    assert caplog.messages == []


async def test_channel_qualifies_the_index_key(kv: FakeRedis, recording_monitoring: RecordingMonitoring) -> None:
    # The same provider id under a different channel is a distinct entry — never cross-resolved.
    await send_receipts.index_send("whatsapp", ["shared-id"], trace_id="t-wa", span_id="s-wa")

    assert await send_receipts.record_send_receipt("twilio", "shared-id", DeliveryReceipt.DELIVERED) is False
    assert await send_receipts.record_send_receipt("whatsapp", "shared-id", DeliveryReceipt.DELIVERED) is True
