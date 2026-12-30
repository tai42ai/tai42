"""The order of outbound sends to one participant on a channel that confirms delivery by receipt.

A channel declaring ``confirms_delivery_by_receipt`` only ACCEPTS a returned send; the next send
to the same participant waits for the previous one's delivery receipt, bounded by the receipt wait.
Every store here runs its real scripts on ``fakeredis``; the receipts arrive through the platform's
receipt door, as a channel's status webhook delivers them. Every test runs in virtual time: a wait
takes exactly the seconds the product asks for."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from itertools import pairwise

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelNotification, SendOutcome
from tai42_contract.conversations import AnswerPart, DeliveryReceipt
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, poll_until

from tai42_skeleton.app.conversations_facet import ConversationsFacet
from tai42_skeleton.app.instance import app as skeleton_app
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_channel as delivery_channel_module
from tai42_skeleton.conversations.ledger import ChannelSendLedger
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.send_models import SentMessage
from tai42_skeleton.conversations.send_scope import current_send_scope, send_scope
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import outcome as outcome_module

from .conftest import RETENTION, LuaEnv, _channel_route, _FakeApp, create_record, install_send_channel, send_records
from .delivery_harness import ScriptedSendChannel, answered_parts_record, drain_spawned_deliveries, no_grace_timers

# Every ``notify_user`` send also writes the in-app notifications feed.
pytestmark = pytest.mark.usefixtures("sink_redis", no_grace_timers.__name__)

_CHANNEL = "twilio"
_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_OTHER_ADDRESS = "+15550003333"
_WAIT = 0.3


class ReceiptChannel(ScriptedSendChannel):
    """A channel whose returned send is only accepted; its delivery is reported later by receipt.

    ``sent_at`` stamps the monotonic time of every send, in send order."""

    confirms_delivery_by_receipt = True

    def __init__(self, prefix: str = "w1", **kwargs) -> None:
        self.sent_at: list[float] = []
        super().__init__(prefix, watch=lambda: self.sent_at.append(time.monotonic()), **kwargs)


class FanOutChannel(ReceiptChannel):
    """A receipt channel whose one notification goes out as ``messages`` provider messages.

    Between two of them it holds through the platform's facet for the previous one's receipt.
    ``slow_first`` is the medium's time the first message takes to answer, and ``slow_after_hold``
    the time the message after the first hold takes. ``provider_ids`` lists every provider message
    sent, in send order, and ``sent_at`` stamps each of them."""

    def __init__(self, messages: int, *, slow_first: float = 0.0, slow_after_hold: float = 0.0) -> None:
        self.provider_ids: list[str] = []
        self._messages = messages
        self._slow_first = slow_first
        self._slow_after_hold = slow_after_hold
        super().__init__()

    async def notify(self, notification) -> SendOutcome:
        self.sends.append(notification.message)
        ids: list[str] = []
        await asyncio.sleep(self._slow_first)
        for index in range(self._messages):
            if ids:
                await ConversationsFacet(skeleton_app).await_delivery(_CHANNEL, ids[-1])
                # A medium call always yields to the loop, where a spent bound cuts it.
                await asyncio.sleep(self._slow_after_hold if index == 1 else 0)
            ids.append(f"{self._prefix}-{len(self.sends)}-{index}")
            self.provider_ids.append(ids[-1])
            self.sent_at.append(time.monotonic())
        return self.outcome(notification, ids)


class EarlyReceiptChannel(ReceiptChannel):
    """A receipt channel whose provider reports the first message ``status`` before its own answer.

    That answer comes ``delay`` after the report; ``sent_at`` stamps the first message at it."""

    def __init__(self, status: DeliveryReceipt, *, delay: float) -> None:
        self._status = status
        self._delay = delay
        super().__init__()

    async def notify(self, notification) -> SendOutcome:
        outcome = await super().notify(notification)
        if len(self.sends) == 1:
            with pytest.raises(LookupError):
                await _receipt("w1-1", self._status, errors=[{"code": 41}])
            await asyncio.sleep(self._delay)
            self.sent_at[0] = time.monotonic()
        return outcome


def _seconds(*expected: float):
    """``expected`` durations, exact but for the rounding of an epoch timestamp."""
    return pytest.approx(list(expected), abs=0.001)


def _gaps(channel: ReceiptChannel) -> list[float]:
    """The seconds between each message ``channel`` sent and the next."""
    return [after - before for before, after in pairwise(channel.sent_at)]


def _bounds(monkeypatch, *, send_timeout: float, receipt_wait: float, lease: int) -> None:
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS", str(send_timeout))
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS", str(receipt_wait))
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CLAIM_LEASE_SECONDS", str(lease))


@pytest.fixture
def holds_past_the_send_bound(monkeypatch):
    """Holds inside one notify that together outlast the send bound; requested before ``lua_env``."""
    _bounds(monkeypatch, send_timeout=0.5, receipt_wait=0.3, lease=120)


@pytest.fixture
def holds_past_the_lease(monkeypatch):
    """Holds inside one notify that together outlast the claim lease and the settle deadline; before ``lua_env``."""
    _bounds(monkeypatch, send_timeout=0.4, receipt_wait=0.5, lease=1)
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS", "0.5")


@pytest.fixture
def holds_around_the_medium_past_the_lease(monkeypatch):
    """A hold before a send and a hold inside it that, with the medium's time between them, outlast
    the claim lease while one hold and the medium's bound stay under it; requested before ``lua_env``."""
    _bounds(monkeypatch, send_timeout=0.5, receipt_wait=0.4, lease=1)
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS", "0.5")


@pytest.fixture(autouse=True)
def _receipt_settings(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CLAIM_LEASE_SECONDS", "120")
    monkeypatch.setenv("CONVERSATIONS_MAX_MESSAGE_CHARS", f'{{"{_CHANNEL}": 1000}}')
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS", str(_WAIT))
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_RECEIPT_POLL_SECONDS", "0.02")


@pytest.fixture
def wire(monkeypatch) -> Callable[[ScriptedSendChannel], ScriptedSendChannel]:
    """Answer the delivery machine's and ``notify_user``'s channel lookups with one channel."""

    def _wire(channel: ScriptedSendChannel) -> ScriptedSendChannel:
        monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))
        return install_send_channel(monkeypatch, channel)

    return _wire


def _parts(*messages: str) -> list[AnswerPart]:
    return [AnswerPart(message=message) for message in messages]


async def _start_delivery(lua_env: LuaEnv, record: ConversationRecord) -> asyncio.Task[bool]:
    """Create and claim ``record``, then drive its channel send in the background."""
    store = lua_env.store
    await create_record(store, record)
    assert await store.claim_delivery(record.message_id, time.time(), "worker-1", 120) == 1
    stored = await store.get_record(record.message_id)
    assert stored is not None
    return asyncio.ensure_future(delivery_channel_module._deliver_channel(store, stored, "worker-1", store.settings))


async def _indexed(lua_env: LuaEnv, provider_message_id: str) -> bool:
    """Whether the outbound index maps ``provider_message_id``: the id a receipt resolves through."""
    return await lua_env.store.resolve_outbound(_CHANNEL, provider_message_id) is not None


async def _receipt(provider_message_id: str, status: DeliveryReceipt = DeliveryReceipt.DELIVERED, errors=None):
    await delivery_module.record_delivery_status(_CHANNEL, provider_message_id, status, errors=errors)


async def _status(lua_env: LuaEnv, message_id: str) -> DeliveryStatus:
    record = await lua_env.store.get_record(message_id)
    assert record is not None
    return record.delivery_status


@in_virtual_time
async def test_each_part_waits_for_the_previous_parts_delivery_receipt(lua_env, wire):
    channel = wire(ReceiptChannel())
    task = await _start_delivery(lua_env, answered_parts_record("m-order", _parts("first", "second", "third")))

    await poll_until(lambda: channel.sends == ["first"])
    await asyncio.sleep(0.1)
    assert channel.sends == ["first"]

    await poll_until(lambda: _indexed(lua_env, "w1-1"))
    await _receipt("w1-1")
    await poll_until(lambda: channel.sends == ["first", "second"])
    await asyncio.sleep(0.1)
    assert channel.sends == ["first", "second"]

    await poll_until(lambda: _indexed(lua_env, "w1-2"))
    await _receipt("w1-2")
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert channel.sends == ["first", "second", "third"]


@in_virtual_time
async def test_a_missing_receipt_releases_the_next_part_after_the_wait_with_one_warning(lua_env, wire, caplog):
    channel = wire(ReceiptChannel())
    with caplog.at_level(logging.WARNING):
        task = await _start_delivery(lua_env, answered_parts_record("m-late", _parts("first", "second")))
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", "second"]
    assert _gaps(channel) == _seconds(_WAIT)
    [warning] = [r.getMessage() for r in caplog.records if "no delivery receipt" in r.getMessage()]
    assert "w1-1" in warning
    assert repr(_CHANNEL) in warning
    assert repr(_ADDRESS) in warning
    assert "0.3s" in warning


@in_virtual_time
async def test_a_failed_receipt_for_the_previous_part_stops_the_answer_and_fails_the_record(lua_env, wire, caplog):
    channel = wire(ReceiptChannel())
    with caplog.at_level(logging.ERROR):
        task = await _start_delivery(lua_env, answered_parts_record("m-failed", _parts("first", "second", "third")))
        await poll_until(lambda: channel.sends == ["first"])
        await poll_until(lambda: _indexed(lua_env, "w1-1"))
        await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", outcome_module._ERROR_ANSWER_TEXT]
    assert await _status(lua_env, "m-failed") is DeliveryStatus.FAILED
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


@in_virtual_time
async def test_a_failed_receipt_reported_during_a_slow_send_stops_the_answer(lua_env, wire, caplog):
    channel = wire(EarlyReceiptChannel(DeliveryReceipt.FAILED, delay=2 * _WAIT + 0.1))
    with caplog.at_level(logging.WARNING):
        task = await _start_delivery(lua_env, answered_parts_record("m-slow-failed", _parts("first", "second")))
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", outcome_module._ERROR_ANSWER_TEXT]
    assert await _status(lua_env, "m-slow-failed") is DeliveryStatus.FAILED
    assert not any("reported no delivery receipt" in message for message in caplog.messages)


@in_virtual_time
async def test_a_delivered_receipt_reported_during_a_slow_send_releases_the_next_part_at_once(lua_env, wire, caplog):
    channel = wire(EarlyReceiptChannel(DeliveryReceipt.DELIVERED, delay=2 * _WAIT + 0.1))
    with caplog.at_level(logging.WARNING):
        task = await _start_delivery(lua_env, answered_parts_record("m-slow-ok", _parts("first", "second")))
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", "second"]
    assert _gaps(channel) == _seconds(0)
    assert not any("reported no delivery receipt" in message for message in caplog.messages)


async def _sent_in_full(lua_env: LuaEnv, message_id: str, *messages: str) -> None:
    """Deliver an answer of ``messages`` for which no receipt arrives while it is sent."""
    task = await _start_delivery(lua_env, answered_parts_record(message_id, _parts(*messages)))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert await _status(lua_env, message_id) is DeliveryStatus.PROVISIONAL


@in_virtual_time
async def test_a_failed_receipt_after_the_wait_let_the_next_part_out_tells_the_participant_once(lua_env, wire):
    channel = wire(ReceiptChannel())
    task = await _start_delivery(lua_env, answered_parts_record("m-late-failed", _parts("first", "second", "third")))
    await poll_until(lambda: channel.sends == ["first", "second"])
    await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", "second", "third", outcome_module._ERROR_ANSWER_TEXT]
    record = await lua_env.store.get_record("m-late-failed")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert [sent.provider_message_ids for sent in record.sends] == [["w1-1"], ["w1-2"], ["w1-3"]]


@in_virtual_time
async def test_a_failed_receipt_after_the_wait_let_the_next_part_out_is_told_when_a_transport_fault_ends_the_answer(
    lua_env, wire
):
    channel = wire(ReceiptChannel(retryable_fail_on=3))
    task = await _start_delivery(lua_env, answered_parts_record("m-late-fault", _parts("first", "second", "third")))
    await poll_until(lambda: _indexed(lua_env, "w1-2"))
    await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", "second", "third", outcome_module._ERROR_ANSWER_TEXT]
    record = await lua_env.store.get_record("m-late-fault")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert record.receipts == {"w1-1": DeliveryStatus.FAILED}


@in_virtual_time
async def test_a_failed_receipt_for_the_last_part_after_an_earlier_parts_delivered_receipt_tells_the_participant(
    lua_env, wire
):
    channel = wire(ReceiptChannel())
    task = await _start_delivery(lua_env, answered_parts_record("m-last-failed", _parts("first", "second")))
    await poll_until(lambda: _indexed(lua_env, "w1-1"))
    await _receipt("w1-1")
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert await _status(lua_env, "m-last-failed") is DeliveryStatus.PROVISIONAL

    await _receipt("w1-2", DeliveryReceipt.FAILED, errors=[{"code": 41}])
    await drain_spawned_deliveries()

    assert await _status(lua_env, "m-last-failed") is DeliveryStatus.FAILED
    assert channel.sends == ["first", "second", outcome_module._ERROR_ANSWER_TEXT]


@in_virtual_time
async def test_a_failed_receipt_after_the_whole_answer_is_out_tells_the_participant_at_once(lua_env, wire):
    channel = wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-out-failed", "first", "second")

    await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    await drain_spawned_deliveries()
    assert await _status(lua_env, "m-out-failed") is DeliveryStatus.FAILED
    assert channel.sends == ["first", "second", outcome_module._ERROR_ANSWER_TEXT]


@in_virtual_time
async def test_a_one_message_answer_reported_failed_tells_the_participant(lua_env, wire):
    channel = wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-one-failed", "only")

    await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    await drain_spawned_deliveries()
    assert await _status(lua_env, "m-one-failed") is DeliveryStatus.FAILED
    assert channel.sends == ["only", outcome_module._ERROR_ANSWER_TEXT]


@in_virtual_time
async def test_a_reply_is_delivered_once_every_message_it_sent_is_reported_delivered(lua_env, wire):
    channel = wire(ReceiptChannel())
    task = await _start_delivery(lua_env, answered_parts_record("m-all", _parts("first", "second")))
    await poll_until(lambda: _indexed(lua_env, "w1-1"))
    await _receipt("w1-1")
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert await _status(lua_env, "m-all") is DeliveryStatus.PROVISIONAL

    await _receipt("w1-2")

    assert await _status(lua_env, "m-all") is DeliveryStatus.DELIVERED
    assert channel.sends == ["first", "second"]


@in_virtual_time
async def test_a_second_failed_receipt_sends_no_second_notice(lua_env, wire):
    channel = wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-twice", "first", "second")

    await _receipt("w1-1", DeliveryReceipt.FAILED)
    await _receipt("w1-2", DeliveryReceipt.FAILED)
    await drain_spawned_deliveries()

    assert await lua_env.store.ingest_receipt("m-twice", "w1-2", DeliveryReceipt.FAILED, time.time()) == 0
    assert channel.sends == ["first", "second", outcome_module._ERROR_ANSWER_TEXT]


@in_virtual_time
async def test_a_failed_receipt_for_a_record_its_sender_already_failed_sends_no_notice(lua_env, wire):
    # The second part meets a transport fault, which fails the record without a notice.
    channel = wire(ReceiptChannel(retryable_fail_on=2))
    task = await _start_delivery(lua_env, answered_parts_record("m-refused", _parts("first", "second")))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert await _status(lua_env, "m-refused") is DeliveryStatus.FAILED

    await _receipt("w1-1", DeliveryReceipt.FAILED)
    await drain_spawned_deliveries()

    assert await lua_env.store.ingest_receipt("m-refused", "w1-1", DeliveryReceipt.FAILED, time.time()) == 0
    assert channel.sends == ["first", "second"]


@in_virtual_time
async def test_a_failed_receipt_after_the_grace_confirmed_the_record_sends_no_notice(lua_env, wire):
    channel = wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-graced", "only")
    assert await lua_env.store.confirm_after_grace("m-graced", time.time()) == 1

    await _receipt("w1-1", DeliveryReceipt.FAILED)
    await drain_spawned_deliveries()

    assert await lua_env.store.ingest_receipt("m-graced", "w1-1", DeliveryReceipt.FAILED, time.time()) == -2
    assert await _status(lua_env, "m-graced") is DeliveryStatus.DELIVERED
    assert channel.sends == ["only"]


@in_virtual_time
async def test_a_failed_receipt_for_a_notify_user_send_sends_no_notice(lua_env, wire, monkeypatch):
    await lua_env.manager.put_route(_channel_route())
    channel = wire(ReceiptChannel())
    traced: list[tuple] = []

    async def _trace(channel_name, provider_message_id, status, *, errors=None) -> bool:
        traced.append((channel_name, provider_message_id, status, errors))
        return True

    monkeypatch.setattr(delivery_module, "record_send_receipt", _trace)
    assert await notify_user(ChannelNotification(message="news", recipient=_ADDRESS), channel=_CHANNEL) == ["w1-1"]

    await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])
    await drain_spawned_deliveries()

    [record] = await send_records(lua_env)
    assert record.delivery_status is DeliveryStatus.FAILED
    assert traced == [(_CHANNEL, "w1-1", DeliveryReceipt.FAILED, [{"code": 41}])]
    assert channel.sends == ["news"]


@in_virtual_time
async def test_a_receipt_before_the_index_is_taken_onto_the_record_by_the_index(lua_env, wire):
    channel = wire(ReceiptChannel())
    await lua_env.store.signal_receipt(_CHANNEL, "w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    task = await _start_delivery(lua_env, answered_parts_record("m-before", _parts("first", "second")))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", outcome_module._ERROR_ANSWER_TEXT]
    record = await lua_env.store.get_record("m-before")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert record.receipts == {"w1-1": DeliveryStatus.FAILED}


@in_virtual_time
async def test_a_notice_that_raises_after_a_failed_receipt_is_logged_and_leaves_the_record_failed(
    lua_env, wire, monkeypatch, caplog
):
    wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-raise", "only")

    async def _raises(*_args) -> None:
        raise RuntimeError("the notice could not be built")

    monkeypatch.setattr(delivery_module, "notify_refusal", _raises)
    with caplog.at_level(logging.ERROR):
        await _receipt("w1-1", DeliveryReceipt.FAILED)
        with pytest.raises(RuntimeError, match="could not be built"):
            await drain_spawned_deliveries()

    assert any("delivery task failed" in r.getMessage() and r.exc_info for r in caplog.records)
    assert await _status(lua_env, "m-raise") is DeliveryStatus.FAILED


@in_virtual_time
async def test_the_receipt_door_answers_before_the_notice_is_sent(lua_env, wire):
    class _HeldNotice(ReceiptChannel):
        def __init__(self) -> None:
            self.released = asyncio.Event()
            super().__init__()

        async def notify(self, notification) -> SendOutcome:
            if notification.message == outcome_module._ERROR_ANSWER_TEXT:
                await self.released.wait()
            return await super().notify(notification)

    channel = _HeldNotice()
    wire(channel)
    await _sent_in_full(lua_env, "m-door", "first", "second")

    started = time.monotonic()
    await asyncio.wait_for(_receipt("w1-1", DeliveryReceipt.FAILED), WAIT_TIMEOUT_S)

    assert time.monotonic() - started == 0
    assert await _status(lua_env, "m-door") is DeliveryStatus.FAILED
    assert channel.sends == ["first", "second"]
    channel.released.set()
    await drain_spawned_deliveries()
    assert channel.sends == ["first", "second", outcome_module._ERROR_ANSWER_TEXT]


@in_virtual_time
async def test_a_failed_receipt_for_a_message_the_records_sends_do_not_name_sends_no_notice(lua_env, wire, caplog):
    channel = wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-stray", "only")
    # A worker whose lease lapsed indexes its own copy after the holder settled the record.
    assert (
        await lua_env.store.index_outbound(
            _CHANNEL, _IDENTITY, _ADDRESS, ["w0-1"], "m-stray", retention_ttl_seconds=RETENTION
        )
        == 1
    )

    with caplog.at_level(logging.WARNING):
        await _receipt("w0-1", DeliveryReceipt.FAILED)
        await drain_spawned_deliveries()

    [warning] = [r for r in caplog.records if "decides nothing" in r.getMessage()]
    assert warning.levelno == logging.WARNING
    assert "w0-1" in warning.getMessage()
    assert "m-stray" in warning.getMessage()
    assert await _status(lua_env, "m-stray") is DeliveryStatus.PROVISIONAL
    assert channel.sends == ["only"]


@in_virtual_time
async def test_a_different_report_of_a_message_already_reported_is_logged_and_the_first_stands(lua_env, wire, caplog):
    wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-changed", "first", "second")
    await _receipt("w1-1")

    with caplog.at_level(logging.ERROR):
        await _receipt("w1-1", DeliveryReceipt.FAILED)

    assert any(
        "or the message's first report; what stands is kept, on the record and on the message's flag alike" in message
        for message in caplog.messages
    )
    [flag] = await lua_env.store.receipt_flags([(_CHANNEL, "w1-1")])
    assert flag is not None
    assert flag.status is DeliveryReceipt.DELIVERED
    assert await _status(lua_env, "m-changed") is DeliveryStatus.PROVISIONAL


@in_virtual_time
async def test_a_record_that_does_not_read_after_its_failed_receipt_is_logged_and_sends_no_notice(
    lua_env, wire, monkeypatch, caplog
):
    channel = wire(ReceiptChannel())
    await _sent_in_full(lua_env, "m-unread", "only")

    async def _no_record(_message_id: str) -> None:
        return None

    monkeypatch.setattr(lua_env.store, "get_record", _no_record)
    with caplog.at_level(logging.ERROR):
        await _receipt("w1-1", DeliveryReceipt.FAILED)
        await drain_spawned_deliveries()

    assert any("m-unread" in m and "does not read" in m for m in caplog.messages)
    assert channel.sends == ["only"]


@in_virtual_time
async def test_a_receipt_that_landed_before_the_hold_releases_the_next_part_at_once(lua_env, wire):
    channel = wire(ReceiptChannel())
    # The provider can report delivery before the send's own return reaches the sender.
    await lua_env.store.signal_receipt(_CHANNEL, "w1-1", DeliveryReceipt.DELIVERED)

    task = await _start_delivery(lua_env, answered_parts_record("m-early", _parts("first", "second")))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", "second"]
    assert channel.sent_at[1] - channel.sent_at[0] == 0


@in_virtual_time
async def test_a_channel_that_declares_nothing_sends_back_to_back_and_writes_no_order_keys(lua_env, wire):
    channel = wire(ScriptedSendChannel("w1"))
    task = await _start_delivery(lua_env, answered_parts_record("m-plain", _parts("first", "second", "third")))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["first", "second", "third"]
    assert await lua_env.redis.keys("*:receipt:*") == []
    assert await lua_env.redis.keys("*:order:*") == []


@in_virtual_time
async def test_a_notify_user_send_waits_for_the_answer_last_sent_to_the_same_participant(lua_env, wire):
    channel = wire(ReceiptChannel())
    task = await _start_delivery(lua_env, answered_parts_record("m-cross", _parts("answer")))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    # Another participant of the same channel is not held.
    elsewhere = time.monotonic()
    await notify_user(ChannelNotification(message="elsewhere", recipient=_OTHER_ADDRESS), channel=_CHANNEL)
    assert time.monotonic() - elsewhere == 0

    notice = asyncio.ensure_future(
        notify_user(ChannelNotification(message="follow-up", recipient=_ADDRESS), channel=_CHANNEL)
    )
    await asyncio.sleep(0.1)
    assert channel.sends == ["answer", "elsewhere"]

    await poll_until(lambda: _indexed(lua_env, "w1-1"))
    await _receipt("w1-1")
    assert await asyncio.wait_for(notice, WAIT_TIMEOUT_S) == ["w1-3"]
    assert channel.sends == ["answer", "elsewhere", "follow-up"]


@in_virtual_time
async def test_the_next_part_waits_on_its_own_previous_part_whatever_the_participant_marker_names(lua_env, wire):
    channel = wire(ReceiptChannel())
    store = lua_env.store
    task = await _start_delivery(lua_env, answered_parts_record("m-own", _parts("first", "second", "third")))
    await poll_until(lambda: channel.sends == ["first"])
    await poll_until(lambda: _indexed(lua_env, "w1-1"))
    await _receipt("w1-1")
    await poll_until(lambda: channel.sends == ["first", "second"])

    async def _marker_names_part_two() -> bool:
        marker = await store.previous_outbound(_CHANNEL, _IDENTITY, _ADDRESS)
        return marker is not None and marker.provider_message_id == "w1-2"

    await poll_until(_marker_names_part_two)
    # Another sender's message, already delivered, now names the participant's last message.
    await store.set_previous_outbound(_CHANNEL, _IDENTITY, _ADDRESS, "foreign-1", time.time())
    await store.signal_receipt(_CHANNEL, "foreign-1", DeliveryReceipt.DELIVERED)
    await asyncio.sleep(0.1)
    assert channel.sends == ["first", "second"]

    await poll_until(lambda: _indexed(lua_env, "w1-2"))
    await _receipt("w1-2")
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert channel.sends == ["first", "second", "third"]


@in_virtual_time
async def test_a_resumed_send_sends_its_next_part_at_once(lua_env, wire):
    channel = wire(ReceiptChannel("w2"))
    # A dead worker sent part one; the ledger names its id.
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-resume", len("first"), ["w1-1"], part=0, our_identity=_IDENTITY, retention_ttl_seconds=RETENTION
    )

    started = time.monotonic()
    task = await _start_delivery(lua_env, answered_parts_record("m-resume", _parts("first", "second")))
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.sends == ["second"]
    assert channel.sent_at[0] - started == 0


@in_virtual_time
async def test_a_resumed_send_stops_the_answer_on_a_failed_receipt_for_its_ledgered_last_part(lua_env, wire, caplog):
    channel = wire(ReceiptChannel("w2"))
    store = lua_env.store
    # A dead worker sent part one; its receipt came back FAILED.
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-resume-failed", len("first"), ["w1-1"], part=0, our_identity=_IDENTITY, retention_ttl_seconds=RETENTION
    )
    await store.signal_receipt(_CHANNEL, "w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    with caplog.at_level(logging.ERROR):
        task = await _start_delivery(lua_env, answered_parts_record("m-resume-failed", _parts("first", "second")))
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert "second" not in channel.sends
    assert await _status(lua_env, "m-resume-failed") is DeliveryStatus.FAILED
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


async def _sent_by_a_dead_worker(
    lua_env: LuaEnv, message_id: str, ids: list[str], *, not_indexed: str | None = None
) -> None:
    """``message_id`` claimed by a worker whose lease has since lapsed, which sent one part per id.

    The worker stopped between the ledger and the index of ``not_indexed``.
    """
    store = lua_env.store
    assert await store.claim_delivery(message_id, time.time() - 200, "worker-dead", 120) == 1
    for part, pid in enumerate(ids):
        await ChannelSendLedger(ConversationsSettings()).append(
            message_id, 5, [pid], part=part, our_identity=_IDENTITY, retention_ttl_seconds=RETENTION
        )
        if pid != not_indexed:
            assert (
                await store.index_outbound(
                    _CHANNEL, _IDENTITY, _ADDRESS, [pid], message_id, retention_ttl_seconds=RETENTION
                )
                == 1
            )


@in_virtual_time
async def test_a_takeover_stops_the_answer_on_the_failed_receipt_of_its_last_part_long_after_the_receipt_wait(
    lua_env, wire, caplog
):
    channel = wire(ReceiptChannel("w2"))
    store = lua_env.store
    await create_record(store, answered_parts_record("m-takeover", _parts("first", "second", "third")))
    await _sent_by_a_dead_worker(lua_env, "m-takeover", ["w1-1", "w1-2"])
    with caplog.at_level(logging.ERROR):
        # Both receipts are recorded on the record; the resume's hold reads part two's flag.
        await _receipt("w1-1")
        await _receipt("w1-2", DeliveryReceipt.FAILED, errors=[{"code": 41}])
        # The takeover comes after the lease, long past the receipt wait.
        await asyncio.sleep(2 * _WAIT + 0.1)
        [flag] = await store.receipt_flags([(_CHANNEL, "w1-2")])
        assert flag is not None
        assert flag.status is DeliveryReceipt.FAILED

        assert await store.claim_delivery("m-takeover", time.time(), "worker-2", 120) == 1
        stored = await store.get_record("m-takeover")
        assert stored is not None
        await delivery_channel_module._deliver_channel(store, stored, "worker-2", store.settings)

    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert await _status(lua_env, "m-takeover") is DeliveryStatus.FAILED
    assert any(r.levelno >= logging.ERROR and "m-takeover" in r.getMessage() for r in caplog.records)


@in_virtual_time
@pytest.mark.parametrize("reported", ["w1-1", "w1-2"])
async def test_a_failed_receipt_after_the_wait_let_the_next_part_out_is_told_when_every_attempt_is_spent(
    reported, lua_env, wire
):
    channel = wire(ReceiptChannel("w2"))
    spent = answered_parts_record("m-spent", _parts("first", "second", "third")).model_copy(
        update={"attempts": lua_env.store.settings.delivery_max_attempts}
    )
    await create_record(lua_env.store, spent)
    await _sent_by_a_dead_worker(lua_env, "m-spent", ["w1-1", "w1-2"])
    await _receipt(reported, DeliveryReceipt.FAILED, errors=[{"code": 41}])

    assert await delivery_module.deliver("m-spent") is True

    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert await _status(lua_env, "m-spent") is DeliveryStatus.FAILED


@in_virtual_time
async def test_every_attempt_spent_with_no_failed_receipt_sends_no_notice(lua_env, wire):
    channel = wire(ReceiptChannel("w2"))
    spent = answered_parts_record("m-spent-quiet", _parts("first", "second")).model_copy(
        update={"attempts": lua_env.store.settings.delivery_max_attempts}
    )
    await create_record(lua_env.store, spent)
    await _sent_by_a_dead_worker(lua_env, "m-spent-quiet", ["w1-1"])
    await _receipt("w1-1")

    assert await delivery_module.deliver("m-spent-quiet") is True

    assert channel.sends == []
    assert await _status(lua_env, "m-spent-quiet") is DeliveryStatus.FAILED


@in_virtual_time
async def test_a_resumed_send_that_meets_a_transport_fault_tells_the_failed_receipt_it_resumed_over(lua_env, wire):
    channel = wire(ReceiptChannel("w2", retryable_fail_on=1))
    record = answered_parts_record("m-resume-fault", _parts("first", "after", "third"))
    await create_record(lua_env.store, record)
    await _sent_by_a_dead_worker(lua_env, "m-resume-fault", ["w1-1", "w1-2"])
    await _receipt("w1-1", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    assert await delivery_module.deliver("m-resume-fault") is True

    assert channel.sends == ["third", outcome_module._ERROR_ANSWER_TEXT]
    assert await _status(lua_env, "m-resume-fault") is DeliveryStatus.FAILED


@in_virtual_time
async def test_a_part_ledgered_but_not_indexed_before_its_worker_stopped_is_told_when_every_attempt_is_spent(
    lua_env, wire
):
    channel = wire(ReceiptChannel("w2"))
    store = lua_env.store
    spent = answered_parts_record("m-spent-gap", _parts("first", "after", "third")).model_copy(
        update={"attempts": store.settings.delivery_max_attempts}
    )
    await create_record(store, spent)
    await _sent_by_a_dead_worker(lua_env, "m-spent-gap", ["w1-1", "w1-2"], not_indexed="w1-2")
    assert not await _indexed(lua_env, "w1-2")
    with pytest.raises(LookupError):
        await _receipt("w1-2", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    assert await delivery_module.deliver("m-spent-gap") is True

    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert await _indexed(lua_env, "w1-2")
    # The stopped worker's own index comes late: it changes nothing and tells nobody again.
    assert (
        await store.index_outbound(
            _CHANNEL, _IDENTITY, _ADDRESS, ["w1-2"], "m-spent-gap", retention_ttl_seconds=RETENTION
        )
        == 1
    )
    record = await store.get_record("m-spent-gap")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert record.receipts == {"w1-2": DeliveryStatus.FAILED}
    assert len(channel.sends) == 1


@in_virtual_time
async def test_a_resumed_send_indexes_the_part_its_worker_ledgered_before_stopping(lua_env, wire):
    channel = wire(ReceiptChannel("w2"))
    store = lua_env.store
    await create_record(store, answered_parts_record("m-resume-gap", _parts("first", "after", "third")))
    await _sent_by_a_dead_worker(lua_env, "m-resume-gap", ["w1-1", "w1-2"], not_indexed="w1-2")
    with pytest.raises(LookupError):
        await _receipt("w1-2", DeliveryReceipt.FAILED, errors=[{"code": 41}])

    assert await delivery_module.deliver("m-resume-gap") is True

    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert await _indexed(lua_env, "w1-2")
    record = await store.get_record("m-resume-gap")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.FAILED
    assert record.receipts == {"w1-2": DeliveryStatus.FAILED}


def _flag_key(provider_message_id: str) -> str:
    return ConversationsSettings().keyspace.receipt_flag_key(_CHANNEL, provider_message_id)


def _retention_ms(lua_env: LuaEnv) -> int:
    return lua_env.store.settings.answer_retention_ttl_seconds * 1000


@in_virtual_time
async def test_a_receipts_flag_lives_the_answer_retention(lua_env):
    store = lua_env.store

    async def _lives_the_retention(provider_message_id: str) -> bool:
        ttl_ms = await lua_env.redis.pttl(_flag_key(provider_message_id))
        return _retention_ms(lua_env) - 60_000 < ttl_ms <= _retention_ms(lua_env)

    await store.signal_receipt(_CHANNEL, "unknown-1", DeliveryReceipt.DELIVERED)
    assert await _lives_the_retention("unknown-1")

    await create_record(store, answered_parts_record("m-done", _parts("first")))
    assert await store.claim_delivery("m-done", time.time(), "worker-1", 120) == 1
    # The provider reports one message before its send returns, and says nothing of the other.
    await store.signal_receipt(_CHANNEL, "w1-1", DeliveryReceipt.DELIVERED)
    assert (
        await store.index_outbound(
            _CHANNEL, _IDENTITY, _ADDRESS, ["w1-1", "w1-2"], "m-done", retention_ttl_seconds=RETENTION
        )
        == 1
    )
    assert await _lives_the_retention("w1-1")
    assert await lua_env.redis.exists(_flag_key("w1-2")) == 0

    sent = [SentMessage(part=0, chars=5, provider_message_ids=["w1-1", "w1-2"])]
    assert (
        await store.mark_provisional("m-done", sent, 1, time.time(), "worker-1", retention_ttl_seconds=RETENTION) == 1
    )
    await _receipt("w1-2")
    assert await _lives_the_retention("w1-2")


@in_virtual_time
async def test_the_receipt_door_flags_the_receipt_before_resolving_its_id(lua_env):
    with pytest.raises(LookupError):
        await _receipt("unknown-1", DeliveryReceipt.FAILED, errors={"code": 1})

    [flag] = await lua_env.store.receipt_flags([(_CHANNEL, "unknown-1")])
    assert flag is not None
    assert flag.status is DeliveryReceipt.FAILED
    assert flag.errors == {"code": 1}
    key = ConversationsSettings().keyspace.receipt_flag_key(_CHANNEL, "unknown-1")
    assert await lua_env.redis.hget(key, "status") == DeliveryReceipt.FAILED.value


@in_virtual_time
async def test_await_delivery_returns_once_the_message_is_reported_delivered(lua_env):
    await lua_env.store.signal_receipt(_CHANNEL, "p-1", DeliveryReceipt.DELIVERED)
    started = time.monotonic()

    await ConversationsFacet(skeleton_app).await_delivery(_CHANNEL, "p-1")

    assert time.monotonic() - started == 0


@in_virtual_time
async def test_await_delivery_raises_a_non_retryable_error_carrying_the_detail_of_a_failed_receipt(lua_env):
    await lua_env.store.signal_receipt(_CHANNEL, "p-2", DeliveryReceipt.FAILED, errors=[{"code": 42}])

    with pytest.raises(ChannelDeliveryError, match=r"'code': 42") as raised:
        await ConversationsFacet(skeleton_app).await_delivery(_CHANNEL, "p-2")

    assert raised.value.retryable is False


@in_virtual_time
async def test_await_delivery_warns_and_returns_when_no_receipt_arrives_in_time(lua_env, caplog):
    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        await ConversationsFacet(skeleton_app).await_delivery(_CHANNEL, "p-3")

    assert current_send_scope() is None
    assert [time.monotonic() - started] == _seconds(_WAIT)
    [warning] = [r.getMessage() for r in caplog.records if "no delivery receipt" in r.getMessage()]
    assert "p-3" in warning
    assert repr(_CHANNEL) in warning


@in_virtual_time
async def test_a_keepalive_that_raises_stops_the_wait_and_restarts_the_medium_clock():
    async def _refused() -> None:
        raise RuntimeError("the store refused the refresh")

    waited: list[bool] = []
    async with send_scope(0.5, _refused) as clock:
        scope = current_send_scope()
        assert scope is not None
        with pytest.raises(RuntimeError, match="refused the refresh"):
            async with scope.platform_wait():
                waited.append(True)
        assert clock.when() is not None

    assert waited == []


@in_virtual_time
async def test_the_holds_inside_one_notify_do_not_spend_the_sends_medium_bound(
    holds_past_the_send_bound, lua_env, wire, caplog
):
    # Three holds of 0.3s each inside one notify: 0.9s of the platform's waiting against a 0.5s bound.
    channel = wire(FanOutChannel(4))
    with caplog.at_level(logging.WARNING):
        task = await _start_delivery(lua_env, answered_parts_record("m-fan", _parts("one")))
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    record = await lua_env.store.get_record("m-fan")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    [sent] = record.sends
    assert sent.provider_message_ids == channel.provider_ids
    assert len(channel.provider_ids) == 4
    assert _gaps(channel) == _seconds(0.3, 0.3, 0.3)
    warnings = [r.getMessage() for r in caplog.records if "reported no delivery receipt within 0.3s" in r.getMessage()]
    assert len(warnings) == 3
    assert not any("did not answer within" in r.getMessage() for r in caplog.records)


@in_virtual_time
async def test_the_claim_is_kept_alive_by_every_hold_inside_a_notify(holds_past_the_lease, lua_env, wire):
    # Four holds of 0.5s inside one notify outlast the 1s claim lease taken before the chunk.
    channel = wire(FanOutChannel(5))
    task = await _start_delivery(lua_env, answered_parts_record("m-lease", _parts("one")))
    await poll_until(lambda: len(channel.provider_ids) >= 4)

    assert await lua_env.store.claim_delivery("m-lease", time.time(), "worker-2", 1) == 0

    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    record = await lua_env.store.get_record("m-lease")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert [sent.provider_message_ids for sent in record.sends] == [channel.provider_ids]
    assert len(channel.provider_ids) == 5
    assert _gaps(channel) == _seconds(0.5, 0.5, 0.5, 0.5)


@in_virtual_time
async def test_a_later_part_keeps_its_claim_from_the_hold_before_it_through_the_hold_inside_it(
    holds_around_the_medium_past_the_lease, lua_env, wire
):
    # Part two holds 0.4s for part one's receipt, its first message takes 0.4s of the medium's
    # time, then it holds 0.4s inside the notify: 1.2s after its claim against a 1s lease.
    channel = wire(FanOutChannel(2, slow_first=0.4))
    task = await _start_delivery(lua_env, answered_parts_record("m-later", _parts("one", "two")))
    await poll_until(lambda: len(channel.provider_ids) >= 3)
    await asyncio.sleep(0.3)

    assert await lua_env.store.claim_delivery("m-later", time.time(), "worker-2", 1) == 0

    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    record = await lua_env.store.get_record("m-later")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert [sent.provider_message_ids for sent in record.sends] == [channel.provider_ids[:2], channel.provider_ids[2:]]
    assert _gaps(channel) == _seconds(0.4, 0.8, 0.4)


@in_virtual_time
async def test_a_single_send_with_holds_inside_it_completes_and_is_not_settled_while_live(
    holds_past_the_lease, lua_env, wire
):
    await lua_env.manager.put_route(_channel_route())
    channel = wire(FanOutChannel(5))
    notice = asyncio.ensure_future(
        notify_user(ChannelNotification(message="notice", recipient=_ADDRESS), channel=_CHANNEL)
    )
    await poll_until(lambda: len(channel.provider_ids) >= 4)
    [sending] = await send_records(lua_env)
    settings = lua_env.store.settings
    # Past the settle deadline the record was begun with; the holds since moved it on.
    begun_deadline = sending.created_at + settings.delivery_send_timeout_seconds + settings.delivery_claim_lease_seconds
    assert time.time() > begun_deadline

    assert await lua_env.store.settle_due_sends() == []
    assert await _status(lua_env, sending.message_id) is DeliveryStatus.SENDING

    assert await asyncio.wait_for(notice, WAIT_TIMEOUT_S) == channel.provider_ids
    assert len(channel.provider_ids) == 5
    assert _gaps(channel) == _seconds(0.5, 0.5, 0.5, 0.5)
    assert await _status(lua_env, sending.message_id) is DeliveryStatus.PROVISIONAL


@in_virtual_time
async def test_the_medium_bound_still_cuts_a_provider_that_does_not_answer_after_a_hold_in_a_reply(
    holds_past_the_send_bound, lua_env, wire, caplog
):
    # The hold is not counted; the 0.6s the provider takes after it is the medium's, past its 0.5s bound.
    channel = wire(FanOutChannel(3, slow_after_hold=0.6))
    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        task = await _start_delivery(lua_env, answered_parts_record("m-slow", _parts("one")))
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)

    assert channel.provider_ids == ["w1-1-0"]
    # The 0.3s hold, then the medium's whole 0.5s.
    assert [time.monotonic() - started] == _seconds(0.3 + 0.5)
    assert await _status(lua_env, "m-slow") is DeliveryStatus.PENDING_DELIVERY
    assert any("did not answer within 0.5s" in r.getMessage() for r in caplog.records)


@in_virtual_time
async def test_the_medium_bound_still_cuts_a_provider_that_does_not_answer_after_a_hold_in_a_single_send(
    holds_past_the_send_bound, lua_env, wire
):
    await lua_env.manager.put_route(_channel_route())
    channel = wire(FanOutChannel(3, slow_after_hold=0.6))
    started = time.monotonic()

    with pytest.raises(ChannelDeliveryError, match=r"did not answer within 0\.5s") as raised:
        await notify_user(ChannelNotification(message="notice", recipient=_ADDRESS), channel=_CHANNEL)

    assert raised.value.retryable is False
    assert channel.provider_ids == ["w1-1-0"]
    # The 0.3s hold, then the medium's whole 0.5s.
    assert [time.monotonic() - started] == _seconds(0.3 + 0.5)
    [record] = await send_records(lua_env)
    assert record.delivery_status is DeliveryStatus.OUTCOME_UNKNOWN
