"""Per-message channel-door delivery: the resumable multi-chunk send that keeps a re-drive from
re-sending what a provider already accepted, ordered multi-message (rich part) delivery, the
fan-out cap, and the leased send loop.

A crashed worker is a channel raising something the executor does NOT handle, so the send is
abandoned exactly where the process would have died; the ledger decides WHERE a pick-up resumes."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, date, datetime
from typing import Literal, cast

import pytest
from tai42_contract.channels import ChannelTemplate, ReplyOption, SendOutcome
from tai42_contract.conversations import (
    AnswerPart,
    ChannelConversationRoute,
    ConversationRoute,
    DeliveryReceipt,
    ReplyTexts,
)
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX
from tai42_contract.interactions.models import MediaItem, MediaKind
from tai42_kit.time_testing import poll_until
from tests._fakes.addressing_channels import AddressingChannel
from tests._fakes.reply_texts import reply_texts_in
from tests._fakes.target_configs import NoTargetConfigs

from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import delivery_channel as delivery_channel_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import sends as sends_module
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.ledger import ChannelSendLedger
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import masked_part
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.route_connection import RouteConnectionRefusedError
from tai42_skeleton.conversations.session_replies import SESSION_REPLY_PRINCIPAL
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.target_config import ConversationTargetConfigStore
from tai42_skeleton.conversations.turn import outcome as outcome_module

from .._deployment_settings import set_public_base_url
from .conftest import RETENTION, FakeManager, _FakeApp, create_record, sent, sent_ids
from .delivery_harness import (
    CHUNK_CHARS,
    ScriptedSendChannel,
    WorkerDiedError,
    answered_channel_record,
    answered_parts_record,
    delivery_claim,
    delivery_redis,
    delivery_settings_env,
    drain_spawned_deliveries,
    expire_delivery_claim,
    forget_record_before,
    leftover_deliveries_cancelled,
    no_grace_timers,
    pass_delivery_lease,
    stored_record,
)
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures(
    delivery_redis.__name__,
    delivery_settings_env.__name__,
    no_grace_timers.__name__,
    leftover_deliveries_cancelled.__name__,
)

#: Every answer in this module is chunked at this width, so a handful of characters makes
#: a genuinely multi-chunk send.


@pytest.fixture
def store(delivery_redis: FakeRecordRedis) -> ConversationRecordStore:
    return ConversationRecordStore(ConversationsSettings())


class MediaFakeChannel(AddressingChannel):
    """Records the FULL notification of every send (so a test can assert the media it carried)
    and ADVERTISES media support, so the executor's capability guard lets a media part through.
    ``crash_on`` abandons the send on the nth notification (a dead worker), matching
    :class:`ScriptedSendChannel` — used to prove a media-only part resumes without re-sending."""

    supports_media_notifications = True

    def __init__(self, prefix: str = "out", *, crash_on: int | None = None) -> None:
        self.notifications: list = []
        self._prefix = prefix
        self._crash_on = crash_on

    async def notify(self, notification) -> SendOutcome:
        self.notifications.append(notification)
        if self._crash_on is not None and len(self.notifications) == self._crash_on:
            raise WorkerDiedError("the worker died mid-send")
        return self.outcome(notification, [f"{self._prefix}-{len(self.notifications)}"])


def _wire_channel(monkeypatch, channel) -> None:
    monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))


def _channel_route(reply_texts: ReplyTexts | None = None, locale: str | None = None) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name="line",
        door="channel:twilio",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        our_identity="+15550001111",
        runs_as_fingerprint="fp-1",
        reply_texts=reply_texts,
        locale=locale,
    )


class _FakeRouteManager(FakeManager):
    """Resolves the one route the refusal notice looks up; ``route`` is swapped by a test that
    exercises a route-carried ``reply_texts.error``."""

    def __init__(self, route: ConversationRoute | None) -> None:
        super().__init__()
        self.route = route
        self.target_configs = cast(ConversationTargetConfigStore, NoTargetConfigs())

    async def get_route(self, name: str) -> ConversationRoute | None:
        return self.route


@pytest.fixture(autouse=True)
def route_manager(monkeypatch, delivery_settings_env) -> _FakeRouteManager:
    """Wire the could-not-deliver notice's route lookup to a hermetic in-memory route (no
    ``reply_texts.error``, so the notice is the built-in uniform text by default)."""
    manager = _FakeRouteManager(_channel_route())
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    return manager


# -- a partial multi-chunk send resumes instead of re-sending ------------------


async def test_a_partial_send_resumes_at_the_first_unsent_chunk(monkeypatch, delivery_redis, store):
    """The duplicate this exists to prevent: a send whose worker died after two of four
    chunks. The re-drive must send chunks three and four ONLY — a human must never be
    texted chunk one or two a second time."""
    answer = "aaaaaaaaaabbbbbbbbbbccccccccccdddddddddd"
    await create_record(store, answered_channel_record("m-part", answer))

    dying = ScriptedSendChannel("w1", crash_on=3)
    _wire_channel(monkeypatch, dying)
    assert await store.claim_delivery("m-part", time.time(), "worker-1", 120) == 1
    with pytest.raises(WorkerDiedError):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-part"), "worker-1", store.settings
        )
    assert dying.sends == ["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc"]
    assert (await stored_record(store, "m-part")).delivery_status is DeliveryStatus.PENDING_DELIVERY

    # The dead worker's lease lapses, and the sweep's re-drive picks the record up.
    expire_delivery_claim(delivery_redis, "m-part")
    pass_delivery_lease(monkeypatch)
    resuming = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, resuming)
    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert resuming.sends == ["cccccccccc", "dddddddddd"]
    record = await stored_record(store, "m-part")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    # The record names every id both workers produced, in send order.
    assert sent_ids(record) == ["w1-1", "w1-2", "w2-1", "w2-2"]


async def test_a_resumed_send_reindexes_what_the_ledger_already_knows(monkeypatch, delivery_redis, store):
    """A receipt naming a chunk accepted just before the crash must still resolve to its
    record, even if the crash landed between the ledger append and the reverse index."""
    answer = "aaaaaaaaaabbbbbbbbbb"
    await create_record(store, answered_channel_record("m-index", answer))
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-index", CHUNK_CHARS, ["w1-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )
    assert await store.resolve_outbound("twilio", "w1-1") is None

    _wire_channel(monkeypatch, ScriptedSendChannel("w2"))
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-index"), "worker-2", store.settings
    )

    assert await store.resolve_outbound("twilio", "w1-1") == "m-index"


async def test_a_send_interrupted_after_its_last_chunk_re_sends_nothing(monkeypatch, delivery_redis, store):
    """The whole answer was already out and only the record write was lost. The re-drive
    sends nothing at all and just closes the record."""
    answer = "aaaaaaaaaabbbbbbbbbb"
    await create_record(store, answered_channel_record("m-tail", answer))
    ledger = ChannelSendLedger(ConversationsSettings())
    await ledger.append("m-tail", CHUNK_CHARS, ["w1-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION)
    await ledger.append("m-tail", CHUNK_CHARS, ["w1-2"], our_identity="+15550001111", retention_ttl_seconds=RETENTION)

    channel = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-tail"), "worker-2", store.settings
    )

    assert channel.sends == []
    record = await stored_record(store, "m-tail")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert sent_ids(record) == ["w1-1", "w1-2"]


async def test_a_completed_send_leaves_no_ledger_behind(monkeypatch, delivery_redis, store):
    await create_record(store, answered_channel_record("m-clean", "aaaaaaaaaabbbbbbbbbb"))
    _wire_channel(monkeypatch, ScriptedSendChannel())
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-clean"), "worker-1", store.settings
    )

    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-clean") == []


async def test_a_non_retryable_provider_refusal_is_terminal_and_notifies(monkeypatch, delivery_redis, store):
    """A refusal is not a crash: the send has no idempotency key to retry under, so the
    record fails loudly and keeps the ids of the chunks the provider did take. A NON-retryable
    mid-sequence ``ChannelDeliveryError`` (a vendor validation rejection / hard 4xx) is the channel
    refusing a reachable participant's reply, so the participant IS told the could-not-deliver
    notice after the record is failed."""
    channel = ScriptedSendChannel("w1", fail_on=2)
    await create_record(store, answered_channel_record("m-refused", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-refused"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-refused")).delivery_status is DeliveryStatus.FAILED
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-refused") == []
    assert await store.resolve_outbound("twilio", "w1-1") == "m-refused"
    # Two answer chunks were attempted (the second raised before its ledger write), then the notice.
    assert channel.sends == ["aaaaaaaaaa", "bbbbbbbbbb", outcome_module._ERROR_ANSWER_TEXT]


async def test_a_retryable_provider_refusal_is_terminal_with_no_notice(monkeypatch, delivery_redis, store):
    """A RETRYABLE mid-sequence ``ChannelDeliveryError`` (a transport fault, a medium 5xx) means the
    participant could not be reached, so it fails the record with NO could-not-deliver notice — the
    boundary the retryable flag draws, matching the transport-exhaustion path. The record is failed
    at once, so the transient fault never spends the whole attempt budget on a re-send."""
    channel = ScriptedSendChannel("w1", retryable_fail_on=2)
    await create_record(store, answered_channel_record("m-transient", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-transient"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-transient")).delivery_status is DeliveryStatus.FAILED
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-transient") == []
    # Only the two answer chunks were attempted; no notice went out.
    assert channel.sends == ["aaaaaaaaaa", "bbbbbbbbbb"]
    assert outcome_module._ERROR_ANSWER_TEXT not in channel.sends


async def test_a_permanent_input_refusal_is_terminal_and_notifies_the_participant(monkeypatch, delivery_redis, store):
    """A ``ChannelInputError`` is a permanent refusal of the input's shape — retrying cannot
    succeed, so the record fails terminally (never re-driven), exactly as a delivery refusal
    is, and keeps the ids of the chunks the provider did take. The channel is reachable but
    refused the reply, so the participant is told the uniform could-not-deliver notice AFTER the
    record is failed, and the ledger is cleared."""
    channel = ScriptedSendChannel("w1", input_fail_on=2)
    await create_record(store, answered_channel_record("m-input", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-input"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-input")).delivery_status is DeliveryStatus.FAILED
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-input") == []
    assert await store.resolve_outbound("twilio", "w1-1") == "m-input"
    # The last send is the uniform notice — the two answer chunks attempted, then the notice.
    assert channel.sends == ["aaaaaaaaaa", "bbbbbbbbbb", outcome_module._ERROR_ANSWER_TEXT]


async def test_a_refusal_notice_uses_the_route_reply_texts_error_when_set(
    monkeypatch, delivery_redis, store, route_manager
):
    """The could-not-deliver notice resolves the route's own ``reply_texts.error`` when it carries
    one — the SAME uniform text the failed park-completion path delivers — not the built-in
    default."""
    spanish = "Lo sentimos, no pudimos entregar la respuesta."
    route_manager.route = _channel_route(reply_texts=reply_texts_in("es", error=spanish), locale="es")
    monkeypatch.setenv("CONVERSATIONS_MAX_OUTBOUND_CHUNKS", "3")
    store = ConversationRecordStore(ConversationsSettings())
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-huge-es", "x" * (10 * CHUNK_CHARS)))

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-huge-es"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-huge-es")).delivery_status is DeliveryStatus.FAILED
    assert channel.sends == [spanish]


async def test_a_refusal_notice_that_fails_is_logged_and_leaves_the_record_failed(monkeypatch, delivery_redis, caplog):
    """The notice send is best-effort and loud: when the channel refuses it too, the failure is
    logged at ERROR, the record stays terminally ``failed``, and the notice is NEVER retried
    (the channel's ``notify`` is called exactly once — for the notice)."""
    monkeypatch.setenv("CONVERSATIONS_MAX_OUTBOUND_CHUNKS", "3")
    store = ConversationRecordStore(ConversationsSettings())
    # The very first (and only) send — the notice — is refused by the channel.
    channel = ScriptedSendChannel(fail_on=1)
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-huge-noticefail", "x" * (10 * CHUNK_CHARS)))

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.channel_refusal"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-huge-noticefail"), "worker-1", store.settings
        )

    assert (await stored_record(store, "m-huge-noticefail")).delivery_status is DeliveryStatus.FAILED
    assert len(channel.sends) == 1  # only the notice was attempted, never retried
    assert any(
        "could not deliver the client-safe could-not-deliver notice" in record.message
        and record.levelno == logging.ERROR
        for record in caplog.records
    )


def _unrenderable_record(
    message_id: str,
    *,
    operator_send: bool,
    caller_principal: str | None,
    origin: Literal["client", "operator", "send"] = "operator",
    inbound_kind: Literal["message", "event"] = "message",
    inbound_event: dict | None = None,
    engine_originated: bool = False,
) -> ConversationRecord:
    """A channel record carrying a media part a text-only channel cannot render — the refusal
    fixture for the notice-vs-no-notice boundary between a turn the participant sent and one they did not."""
    now = time.time()
    part = AnswerPart(message="pic", media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")])
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id=f"bridge:line:{message_id}",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin=origin,
        operator_send=operator_send,
        engine_originated=engine_originated,
        caller_principal=caller_principal,
        inbound_kind=inbound_kind,
        inbound_event=inbound_event,
        inbound_text="",
        answer_status="answered",
        answer="pic",
        answer_parts=[part],
        created_at=now,
        updated_at=now,
    )


async def test_an_operator_hand_send_refusal_sends_no_participant_notice(monkeypatch, delivery_redis, store):
    """An operator's HAND-injected message (``operator_send``) is not a reply to a participant's
    turn, so a refusal fails the record loudly with NO could-not-deliver notice — the admin
    failed-delivery listing is the signal, exactly as for a transport exhaustion. The uniform
    notice speaks of "your message", which no operator hand-send answers."""
    await create_record(store, _unrenderable_record("m-oper", operator_send=True, caller_principal="op-1"))
    channel = ScriptedSendChannel("w1")  # text-only: no supports_media_notifications
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-oper"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-oper")).delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


async def test_a_completion_delivered_reply_refusal_notifies_the_participant(monkeypatch, delivery_redis, store):
    """A park-completion resumed reply rides ``origin="operator"`` but IS the participant's own
    turn's deferred answer (``operator_send`` is False, the completion principal authorised it), so
    a reachable-channel refusal notifies the participant just as a live turn reply's does."""
    await create_record(
        store, _unrenderable_record("m-cmpl", operator_send=False, caller_principal="system:park-resume")
    )
    channel = ScriptedSendChannel("w1")  # text-only: no supports_media_notifications
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-cmpl"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-cmpl")).delivery_status is DeliveryStatus.FAILED
    # The media answer never went out; the ONE send is the uniform could-not-deliver notice.
    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]


async def test_an_event_turn_reply_refusal_sends_no_participant_notice(monkeypatch, delivery_redis, store, caplog):
    """A turn the participant did not send (an event) earns no could-not-deliver notice when its
    ready reply is refused: the record fails loudly and the refusal is logged at ERROR."""
    await create_record(
        store,
        _unrenderable_record(
            "m-event",
            operator_send=False,
            caller_principal="svc-int",
            origin="client",
            inbound_kind="event",
            inbound_event={"event_id": "evt-1", "kind": "provider.update", "payload": {}},
        ),
    )
    channel = ScriptedSendChannel("w1")  # text-only: no supports_media_notifications
    _wire_channel(monkeypatch, channel)

    with caplog.at_level(logging.ERROR):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-event"), "worker-1", store.settings
        )

    assert (await stored_record(store, "m-event")).delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []
    assert any(r.levelno == logging.ERROR and "m-event" in r.getMessage() for r in caplog.records)


async def test_a_completion_reply_to_an_event_turn_refusal_sends_no_participant_notice(
    monkeypatch, delivery_redis, store
):
    """A park-completion reply that answers an event turn is no answer to anything the participant
    sent, so its refusal sends no notice either; the record fails loudly."""
    await create_record(
        store,
        _unrenderable_record(
            "m-cmpl-event", operator_send=False, caller_principal="system:park-resume", inbound_kind="event"
        ),
    )
    channel = ScriptedSendChannel("w1")  # text-only: no supports_media_notifications
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-cmpl-event"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-cmpl-event")).delivery_status is DeliveryStatus.FAILED
    assert channel.sends == []


@pytest.mark.parametrize(("engine_originated", "sends"), [(False, 1), (True, 0)])
async def test_a_session_reply_refusal_notifies_only_for_a_turn_the_participant_sent(
    monkeypatch, delivery_redis, store, engine_originated, sends
):
    """A session's reply to an input's turn is an answer the participant awaits, so its refusal sends the notice;
    the reply of a turn the session's engine opened answers nothing they sent, so its refusal sends none."""
    await create_record(
        store,
        _unrenderable_record(
            "m-session",
            operator_send=False,
            caller_principal=SESSION_REPLY_PRINCIPAL,
            engine_originated=engine_originated,
        ),
    )
    channel = ScriptedSendChannel("w1")  # text-only: no supports_media_notifications
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-session"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-session")).delivery_status is DeliveryStatus.FAILED
    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT] * sends


async def test_a_refusal_notice_falls_back_and_logs_when_the_route_lookup_faults(
    monkeypatch, delivery_redis, store, caplog
):
    """A fault of the notice's own route lookup must not block it: it falls back to the built-in
    uniform text AND is logged at ERROR (never silent)."""

    class _BrokenManager(_FakeRouteManager):
        lookups = 0

        async def get_route(self, name: str):
            self.lookups += 1
            if self.lookups == 2:  # the delivery reads the route first, for its connection
                raise RuntimeError("route store unavailable")
            return self.route

    manager = _BrokenManager(_channel_route())
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setenv("CONVERSATIONS_MAX_OUTBOUND_CHUNKS", "3")
    store = ConversationRecordStore(ConversationsSettings())
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-routefault", "x" * (10 * CHUNK_CHARS)))

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.channel_refusal"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-routefault"), "worker-1", store.settings
        )

    assert (await stored_record(store, "m-routefault")).delivery_status is DeliveryStatus.FAILED
    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert any("could not read route" in r.message and r.levelno == logging.ERROR for r in caplog.records)


async def test_a_ledger_claiming_more_than_the_answer_refuses_loudly(monkeypatch, delivery_redis, store):
    """A ledger that cannot describe this answer is corrupt state, not a resume point —
    resuming from it would send the wrong text."""
    await create_record(store, answered_channel_record("m-bad", "short"))
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-bad", 99, ["w1-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )
    _wire_channel(monkeypatch, ScriptedSendChannel())

    with pytest.raises(RuntimeError, match="claims 99 character"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-bad"), "worker-1", store.settings
        )


# -- ordered multi-message (rich part) delivery -------------------------------


async def test_a_multi_part_answer_delivers_each_part_as_its_own_message(monkeypatch, delivery_redis, store):
    """An ordered multi-message answer sends each part as its own message, in order, and the
    ledger records the part index of each chunk so a resume tells one part's chunks apart."""
    parts = [AnswerPart(message="first"), AnswerPart(message="second"), AnswerPart(message="third")]
    await create_record(store, answered_parts_record("m-multi", parts))
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-multi"), "worker-1", store.settings
    )

    assert channel.sends == ["first", "second", "third"]
    record = await stored_record(store, "m-multi")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert sent_ids(record) == ["w1-1", "w1-2", "w1-3"]


async def test_a_multi_part_send_refreshes_the_lease_before_every_part(monkeypatch, delivery_redis, store):
    """Every part's send — like every chunk's — goes out under a freshly refreshed lease, so a
    racing sweep can never reclaim the record mid-sequence and double-send a part."""
    parts = [AnswerPart(message="first"), AnswerPart(message="second"), AnswerPart(message="third")]
    await create_record(store, answered_parts_record("m-lease", parts))
    assert await store.claim_delivery("m-lease", time.time() - 300, "worker-1", 120) == 1

    observed: list[float] = []
    channel = ScriptedSendChannel("w1", watch=lambda: observed.append(delivery_claim(delivery_redis, "m-lease")[1]))
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-lease"), "worker-1", store.settings
    )

    assert len(observed) == 3  # one refresh per part
    assert all(expiry > time.time() for expiry in observed)


async def test_a_multi_part_send_stops_and_fails_mid_sequence_on_a_refusal(monkeypatch, delivery_redis, store):
    """A non-retryable provider refusal on part two is terminal STOP-AND-FAIL: part three is never
    sent (order is meaning — message three without two corrupts the answer), the record fails
    loudly, the id of the part that DID land is kept, and the participant is told the uniform
    could-not-deliver notice after the record is failed."""
    parts = [AnswerPart(message="first"), AnswerPart(message="second"), AnswerPart(message="third")]
    await create_record(store, answered_parts_record("m-stopfail", parts))
    channel = ScriptedSendChannel("w1", fail_on=2)
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-stopfail"), "worker-1", store.settings
    )

    # Part three never went out; the notice follows the two attempted parts.
    assert channel.sends == ["first", "second", outcome_module._ERROR_ANSWER_TEXT]
    assert (await stored_record(store, "m-stopfail")).delivery_status is DeliveryStatus.FAILED
    assert await store.resolve_outbound("twilio", "w1-1") == "m-stopfail"


async def test_a_multi_part_send_resumes_at_the_unsent_part(monkeypatch, delivery_redis, store):
    """A worker died after part one. The re-drive resumes at part two using the per-part ledger,
    re-sending neither part one nor a partial of it — a human is never texted part one twice."""
    parts = [AnswerPart(message="first"), AnswerPart(message="second"), AnswerPart(message="third")]
    await create_record(store, answered_parts_record("m-presume", parts))

    # The worker dies on the SECOND send (part 1), after part 0 was ledgered but before part 1
    # is: part 1's chunk is left unledgered so the re-drive re-sends it (a duplicate is the
    # cheap side of a loss), and part 0 is never re-sent.
    dying = ScriptedSendChannel("w1", crash_on=2)
    _wire_channel(monkeypatch, dying)
    with pytest.raises(WorkerDiedError):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-presume"), "worker-1", store.settings
        )
    assert dying.sends == ["first", "second"]  # part 1 was attempted but not ledgered
    # The ledger names part 0 only, so the resume knows part 1 is where to pick up.
    ledgered = await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-presume")
    assert [(c.part, c.chars) for c in ledgered] == [(0, len("first"))]

    # The dead worker's lease lapses; a new worker picks the record up.
    expire_delivery_claim(delivery_redis, "m-presume")
    resuming = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, resuming)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-presume"), "worker-2", store.settings
    )

    assert resuming.sends == ["second", "third"]  # part 0 never re-sent
    record = await stored_record(store, "m-presume")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    # part 0's id (re-indexed from the ledger) then the resumed parts, in order.
    assert sent_ids(record) == ["w1-1", "w2-1", "w2-2"]


async def test_a_single_plain_text_answer_is_one_chunked_part(monkeypatch, delivery_redis, store):
    """A plain single-message answer (answer_parts=None) is sent as:
    one part, chunked by width, its chunks ledgered as part 0 (proven by a mid-send crash below,
    since a completed send clears the ledger)."""
    await create_record(
        store, answered_channel_record("m-single", "aaaaaaaaaabbbbbbbbbb")
    )  # 20 chars, 2 chunks at width 10
    channel = ScriptedSendChannel("w1", crash_on=2)  # crash after the first chunk is ledgered
    _wire_channel(monkeypatch, channel)
    with pytest.raises(WorkerDiedError):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-single"), "worker-1", store.settings
        )

    # The first chunk is ledgered under part 0 — the single-part path is the multi-part loop's
    # degenerate case, byte-for-byte.
    ledgered = await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-single")
    assert [(c.part, c.chars) for c in ledgered] == [(0, CHUNK_CHARS)]

    expire_delivery_claim(delivery_redis, "m-single")  # the dead worker's lease lapses
    resuming = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, resuming)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-single"), "worker-2", store.settings
    )
    assert resuming.sends == ["bbbbbbbbbb"]  # resumed at the unsent remainder, part 0 not re-sent
    assert (await stored_record(store, "m-single")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_a_media_part_is_delivered_with_its_media(monkeypatch, delivery_redis, store):
    """A media part rides a ChannelNotification carrying its media — the executor builds the
    notification from the part's content fields, as a single notification is built."""
    # A short message so this module's width-10 chunking does not split it — the media rides
    # the part's one (final, non-blank) chunk.
    part = AnswerPart(message="look", media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")])
    await create_record(store, answered_parts_record("m-media", [part]))
    channel = MediaFakeChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-media"), "worker-1", store.settings
    )

    assert [n.message for n in channel.notifications] == ["look"]
    assert channel.notifications[0].media is not None
    assert channel.notifications[0].media[0].url == "https://cdn.example/i.png"
    assert (await stored_record(store, "m-media")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_a_media_part_to_a_text_only_channel_is_refused_terminally(monkeypatch, delivery_redis, store):
    """A media part routed to a channel that does not advertise media support can never render,
    so the record fails loudly and terminally with the answer NEVER sent — never re-driven forever.
    The channel is reachable, so the participant is told the uniform could-not-deliver notice."""
    part = AnswerPart(message="pic", media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")])
    await create_record(store, answered_parts_record("m-nocap", [part]))
    channel = ScriptedSendChannel("w1")  # a text-only channel: no supports_media_notifications
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-nocap"), "worker-1", store.settings
    )

    # The media answer never went out; the ONE send is the uniform could-not-deliver notice.
    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert (await stored_record(store, "m-nocap")).delivery_status is DeliveryStatus.FAILED


async def test_a_media_only_part_is_delivered_as_one_text_less_send(monkeypatch, delivery_redis, store):
    """A media-only part (blank message carrying media) delivers ONE notification with a blank
    message and the media — a caption-less image — and a ledger entry (chars=0) is still written
    so a resume knows it went out. A completed send clears the ledger."""
    part = AnswerPart(media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")])
    await create_record(store, answered_parts_record("m-mediaonly", [part]))
    channel = MediaFakeChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-mediaonly"), "worker-1", store.settings
    )

    assert [n.message for n in channel.notifications] == [""]  # no text bubble
    assert channel.notifications[0].media is not None
    assert channel.notifications[0].media[0].url == "https://cdn.example/i.png"
    record = await stored_record(store, "m-mediaonly")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert record.answer == ""  # an all-media answer joins to the empty string
    assert sent_ids(record) == ["w1-1"]
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-mediaonly") == []


async def test_an_ordered_text_media_text_answer_delivers_three_sends_in_order(monkeypatch, delivery_redis, store):
    """An ordered [text, media-only, text] answer sends three messages IN ORDER: the first text,
    then the caption-less media (blank message), then the second text — the media-only part is a
    full message in the sequence, not folded into a neighbour."""
    parts = [
        AnswerPart(message="one"),
        AnswerPart(media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")]),
        AnswerPart(message="three"),
    ]
    await create_record(store, answered_parts_record("m-tmt", parts))
    channel = MediaFakeChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-tmt"), "worker-1", store.settings
    )

    assert [n.message for n in channel.notifications] == ["one", "", "three"]
    assert channel.notifications[0].media is None
    assert channel.notifications[1].media is not None
    assert channel.notifications[1].media[0].url == "https://cdn.example/i.png"
    assert channel.notifications[2].media is None
    record = await stored_record(store, "m-tmt")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert record.answer == "one\n\nthree"  # media-only part contributes nothing to the joined text
    assert sent_ids(record) == ["w1-1", "w1-2", "w1-3"]


async def test_a_media_only_part_is_not_re_sent_on_resume(monkeypatch, delivery_redis, store):
    """A worker died after the media-only part (part 1) was ledgered but before part 2 went out.
    The re-drive resumes at part 2 and re-sends NEITHER the text part 0 NOR the media-only part 1
    — a media-only part's chars=0 ledger entry marks it delivered so a resume never doubles it."""
    parts = [
        AnswerPart(message="one"),
        AnswerPart(media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")]),
        AnswerPart(message="three"),
    ]
    await create_record(store, answered_parts_record("m-mresume", parts))

    # Crash on the THIRD send (part 2), after part 0 and the media-only part 1 are ledgered.
    dying = MediaFakeChannel("w1", crash_on=3)
    _wire_channel(monkeypatch, dying)
    with pytest.raises(WorkerDiedError):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-mresume"), "worker-1", store.settings
        )
    assert [n.message for n in dying.notifications] == ["one", "", "three"]
    ledgered = await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-mresume")
    assert [(c.part, c.chars) for c in ledgered] == [(0, len("one")), (1, 0)]  # media-only ledgers chars=0

    expire_delivery_claim(delivery_redis, "m-mresume")
    resuming = MediaFakeChannel("w2")
    _wire_channel(monkeypatch, resuming)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-mresume"), "worker-2", store.settings
    )

    assert [n.message for n in resuming.notifications] == ["three"]  # part 0 and the media-only not re-sent
    record = await stored_record(store, "m-mresume")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert sent_ids(record) == ["w1-1", "w1-2", "w2-1"]


async def test_a_whitespace_tail_resume_of_a_text_part_sends_nothing(monkeypatch, delivery_redis, store):
    """Regression: a text part ``"aaaaaaaaaa   "`` chunks to ``["aaaaaaaaaa", "   "]``. A crash
    landed after the content chunk was ledgered but before the trailing whitespace chunk's
    ledger-skip, so on resume the whole ``remaining`` is a pure-whitespace tail. It must send
    NOTHING — never a blank ``ChannelNotification("   ")``, which the contract rejects
    (message-non-blank), an uncaught ValidationError that would wedge the record permanently."""
    part = AnswerPart(message="aaaaaaaaaa   ")  # 10 content chars + 3 trailing spaces
    await create_record(store, answered_parts_record("m-wtail", [part]))
    # The content chunk already went out and was ledgered (part 0, chars=10) pre-crash; the
    # whitespace tail's ledger-skip never happened (the crash beat it).
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-wtail", 10, ["w1-1"], part=0, our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )

    channel = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-wtail"), "worker-2", store.settings
    )

    assert channel.sends == []  # the whitespace tail is ledger-skip, never a blank send
    record = await stored_record(store, "m-wtail")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL  # completes cleanly, not wedged
    assert sent_ids(record) == ["w1-1"]


async def test_a_whitespace_tail_resume_of_a_media_part_does_not_re_send_media(monkeypatch, delivery_redis, store):
    """Regression: a part with BOTH text and media — its media rode the content chunk pre-crash.
    A crash landed after that chunk was ledgered but before the trailing whitespace chunk, so on
    resume ``remaining`` is a pure-whitespace tail. It must NOT be marked ``final`` (which would
    DOUBLE-SEND the media); it stays ledger-skip and nothing goes out."""
    part = AnswerPart(
        message="aaaaaaaaaa   ",
        media=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")],
    )
    await create_record(store, answered_parts_record("m-wmedia", [part]))
    # The content chunk (carrying the media, final=True) already went out and was ledgered.
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-wmedia", 10, ["w1-1"], part=0, our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )

    channel = MediaFakeChannel("w2")
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-wmedia"), "worker-2", store.settings
    )

    assert channel.notifications == []  # the media is never re-sent on the whitespace tail
    record = await stored_record(store, "m-wmedia")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert sent_ids(record) == ["w1-1"]


# -- a long send holds its own lease ------------------------------------------


async def test_every_chunk_goes_out_under_a_live_lease(monkeypatch, delivery_redis, store):
    """EVERY chunk — the first one included — must be in flight under a lease this worker
    holds, or the sweep can reclaim the record while a chunk is still going out and both
    workers send it."""
    await create_record(store, answered_channel_record("m-long", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    # The sender's own lease, taken long enough ago that it has ALREADY lapsed: only the
    # per-chunk refresh can carry it through the send.
    assert await store.claim_delivery("m-long", time.time() - 300, "worker-1", 120) == 1
    assert delivery_claim(delivery_redis, "m-long")[1] < time.time()

    observed: list[float] = []
    channel = ScriptedSendChannel("w1", watch=lambda: observed.append(delivery_claim(delivery_redis, "m-long")[1]))
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-long"), "worker-1", store.settings
    )

    assert len(observed) == 3
    assert all(expiry > time.time() for expiry in observed)


async def test_a_chunk_the_provider_never_answers_is_left_unledgered(monkeypatch, delivery_redis):
    """A provider call that hangs past the send timeout is INDETERMINATE: the executor
    stops there and does not ledger the chunk, so a re-drive re-sends it (a duplicate is
    the cheap side) instead of skipping text that may never have gone out."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS", "0.05")
    store = ConversationRecordStore(ConversationsSettings())
    await create_record(store, answered_channel_record("m-hang", "aaaaaaaaaabbbbbbbbbbcccccccccc"))

    channel = ScriptedSendChannel("w1", hang_on=2)
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-hang"), "worker-1", store.settings
    )

    assert channel.sends == ["aaaaaaaaaa", "bbbbbbbbbb"]
    # Only the chunk the provider actually answered for is ledgered, so the resume point
    # sits at the start of the indeterminate chunk.
    ledger = ChannelSendLedger(ConversationsSettings())
    assert [c.chars for c in await ledger.sent_chunks("m-hang")] == [CHUNK_CHARS]
    # The record is left non-terminal for the sweep to re-drive; nothing was truncated.
    assert (await stored_record(store, "m-hang")).delivery_status is DeliveryStatus.PENDING_DELIVERY


async def test_a_send_timeout_at_or_above_the_lease_is_refused(monkeypatch):
    """A send bounded at or above the lease can still be in flight after the sweep has
    re-claimed the record, which is the duplicate the lease exists to prevent."""
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS", "120")
    with pytest.raises(ValueError, match="DELIVERY_SEND_TIMEOUT_SECONDS"):
        ConversationsSettings()


async def test_a_send_in_flight_holds_the_record_against_a_racing_sweep(monkeypatch, delivery_redis, store):
    """The refreshed lease is what the sweep actually respects: a sweep pass over a record
    somebody is mid-send on claims nothing and sends nothing."""
    await create_record(store, answered_channel_record("m-race", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    assert await store.claim_delivery("m-race", time.time() - 300, "worker-1", 120) == 1

    hanging = ScriptedSendChannel("w1", hang_on=3)
    _wire_channel(monkeypatch, hanging)
    sender = asyncio.create_task(
        delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-race"), "worker-1", store.settings
        )
    )
    await poll_until(lambda: len(hanging.sends) == 3)

    sweeper = ScriptedSendChannel("sweeper")
    _wire_channel(monkeypatch, sweeper)
    pass_delivery_lease(monkeypatch)
    await delivery_module.sweep_stalled_deliveries()
    await drain_spawned_deliveries()

    assert sweeper.sends == []
    assert delivery_claim(delivery_redis, "m-race")[0] == "worker-1"

    sender.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sender


async def test_a_send_stops_when_it_loses_the_lease_mid_flight(monkeypatch, delivery_redis, store):
    """Another worker takes the record over while chunk one is in flight. The sender must
    stop there rather than keep texting a human under an authority it no longer holds."""
    await create_record(store, answered_channel_record("m-lost", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    assert await store.claim_delivery("m-lost", time.time(), "worker-1", 120) == 1

    async def _taken_over() -> None:
        if len(channel.sends) == 1:
            expire_delivery_claim(delivery_redis, "m-lost")
            assert await store.claim_delivery("m-lost", time.time(), "worker-2", 120) == 1

    channel = ScriptedSendChannel("w1", watch=_taken_over)
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-lost"), "worker-1", store.settings
    )

    assert channel.sends == ["aaaaaaaaaa"]
    assert (await stored_record(store, "m-lost")).delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert delivery_claim(delivery_redis, "m-lost")[0] == "worker-2"
    # The ledger still names the chunk that did go out, so the new holder resumes after it.
    assert [c.chars for c in await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-lost")] == [CHUNK_CHARS]


async def test_a_worker_that_lost_its_lease_cannot_terminalise_the_record(monkeypatch, delivery_redis, store):
    """The stale-terminal clobber: a worker whose lease lapsed and was taken over raises a
    provider refusal LATE. Its ``failed`` write must not overwrite the holder's record, and
    it must not clear the ledger the holder is resuming from."""
    await create_record(store, answered_channel_record("m-stale", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    assert await store.claim_delivery("m-stale", time.time(), "worker-1", 120) == 1

    async def _taken_over() -> None:
        if len(channel.sends) == 1:
            expire_delivery_claim(delivery_redis, "m-stale")
            assert await store.claim_delivery("m-stale", time.time(), "worker-2", 120) == 1

    # The refusal lands on the SAME chunk the takeover happened on, so worker-1 reaches its
    # terminal write holding nothing.
    channel = ScriptedSendChannel("w1", fail_on=1, watch=_taken_over)
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-stale"), "worker-1", store.settings
    )

    assert (await stored_record(store, "m-stale")).delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert delivery_claim(delivery_redis, "m-stale")[0] == "worker-2"


async def test_a_mid_send_receipt_is_recorded_and_the_last_chunks_receipt_settles_the_record(
    monkeypatch, delivery_redis, store
):
    """A provider posts chunk one's DELIVERED callback while chunks two and three are still
    going out — a sub-second window Twilio routinely hits. The receipt is recorded on the
    in-flight record (the door acks, no raise), never truncating the rest of the answer, and
    the record is delivered once every chunk is reported delivered."""
    await create_record(store, answered_channel_record("m-early", "aaaaaaaaaabbbbbbbbbbcccccccccc"))
    assert await store.claim_delivery("m-early", time.time(), "worker-1", 120) == 1

    async def _receipt_arrives() -> None:
        # Chunk one is indexed and chunk two is in flight — the window a status callback
        # for chunk one actually lands in.
        if len(channel.sends) == 2:
            await delivery_module.record_delivery_status("twilio", "w1-1", DeliveryReceipt.DELIVERED)
            sending = await stored_record(store, "m-early")
            assert sending.delivery_status is DeliveryStatus.PENDING_DELIVERY
            assert sending.receipts == {"w1-1": DeliveryStatus.DELIVERED}

    channel = ScriptedSendChannel("w1", watch=_receipt_arrives)
    _wire_channel(monkeypatch, channel)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-early"), "worker-1", store.settings
    )

    assert channel.sends == ["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc"]
    record = await stored_record(store, "m-early")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert record.receipts == {"w1-1": DeliveryStatus.DELIVERED}

    await delivery_module.record_delivery_status("twilio", "w1-2", DeliveryReceipt.DELIVERED)
    assert (await stored_record(store, "m-early")).delivery_status is DeliveryStatus.PROVISIONAL
    await delivery_module.record_delivery_status("twilio", "w1-3", DeliveryReceipt.DELIVERED)
    assert (await stored_record(store, "m-early")).delivery_status is DeliveryStatus.DELIVERED


async def test_a_stale_failed_write_cannot_undo_a_completed_send(monkeypatch, delivery_redis, store):
    """The other half of the clobber: the answer is fully out and ``provisional``, so a
    late ``failed`` write from a worker that no longer owns the record is refused."""
    await create_record(store, answered_channel_record("m-done", "aaaaaaaaaabbbbbbbbbb"))
    _wire_channel(monkeypatch, ScriptedSendChannel("w2"))
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-done"), "worker-2", store.settings
    )
    assert (await stored_record(store, "m-done")).delivery_status is DeliveryStatus.PROVISIONAL

    assert (
        await store.mark_failed("m-done", 1, time.time(), "worker-1", sends=[], retention_ttl_seconds=RETENTION)
    ).code == -2
    assert (await stored_record(store, "m-done")).delivery_status is DeliveryStatus.PROVISIONAL


# -- a send that can never complete leaves pending_delivery -------------------


async def test_a_corrupt_ledger_drives_the_record_terminal(monkeypatch, delivery_redis, store):
    """A ledger that cannot describe the answer can never resume, so the record must reach
    a terminal state: left pending_delivery it is re-driven every lease expiry forever."""
    await create_record(store, answered_channel_record("m-bad", "short"))
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-bad", 99, ["w1-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )
    _wire_channel(monkeypatch, ScriptedSendChannel())

    with pytest.raises(RuntimeError, match="claims 99 character"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-bad"), "worker-1", store.settings
        )

    record = await stored_record(store, "m-bad")
    assert record.delivery_status is DeliveryStatus.FAILED
    # The attempt is accounted before the ledger is read, so any later fault is bounded too.
    assert record.attempts == 1
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-bad") == []


async def test_a_provisional_record_is_not_re_sent_by_a_second_deliver(monkeypatch, delivery_redis, store):
    """The sweep/spawn race: a deliver() reaching a record after it went provisional must
    claim nothing and re-send nothing — the ledger is cleared, so a re-send would emit the
    whole answer to a human a second time."""
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-prov2", "aaaaaaaaaabbbbbbbbbb"))
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-prov2"), "worker-1", store.settings
    )
    assert channel.sends == ["aaaaaaaaaa", "bbbbbbbbbb"]
    assert (await stored_record(store, "m-prov2")).delivery_status is DeliveryStatus.PROVISIONAL

    resending = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, resending)
    await delivery_module.deliver("m-prov2")

    assert resending.sends == []
    assert (await stored_record(store, "m-prov2")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_deliver_refuses_a_record_that_is_not_pending_after_the_claim(monkeypatch, delivery_redis, store):
    """Defense in depth over the claim: were the claim ever to admit a record past
    pending_delivery, deliver() refuses loudly rather than re-sending a fully sent answer."""
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-guard", "the answer"))
    await store.mark_provisional("m-guard", sent("out-1"), 1, time.time(), "tok", retention_ttl_seconds=RETENTION)

    async def _admit(self, message_id, now, token, lease):
        return 1

    monkeypatch.setattr(records_module.ConversationRecordStore, "claim_delivery", _admit)

    with pytest.raises(RuntimeError, match="not pending_delivery"):
        await delivery_module.deliver("m-guard")
    assert channel.sends == []


async def test_a_refused_reply_forgotten_before_its_failure_is_written_answers_gone_with_no_notice(monkeypatch, store):
    monkeypatch.setenv("CONVERSATIONS_MAX_OUTBOUND_CHUNKS", "3")
    store = ConversationRecordStore(ConversationsSettings())
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-forgotten", "x" * (10 * CHUNK_CHARS)))
    record = await stored_record(store, "m-forgotten")
    forget_record_before(monkeypatch, "m-forgotten", "mark_failed")

    assert await delivery_channel_module._deliver_channel(store, record, "worker-1", store.settings) is False

    assert channel.sends == []
    assert await store.get_record("m-forgotten") is None


async def test_a_resumed_send_forgotten_at_its_attempt_is_not_taken_for_unsent(monkeypatch, store, caplog):
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-forgotten", "aaaaaaaaaabbbbbbbbbb"))
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-forgotten", CHUNK_CHARS, ["w0-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )
    forget_record_before(monkeypatch, "m-forgotten", "bump_attempt")

    assert await delivery_module.deliver("m-forgotten") is True

    assert channel.sends == []
    assert any("m-forgotten is gone" in message and "after 1/2 chunk(s)" in message for message in caplog.messages)


async def test_a_record_forgotten_after_its_full_send_is_logged_gone(monkeypatch, store, caplog):
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-forgotten", "aaaaaaaaaabbbbbbbbbb"))
    caplog.clear()
    forget_record_before(monkeypatch, "m-forgotten", "mark_provisional")

    assert await delivery_module.deliver("m-forgotten") is True

    assert len(channel.sends) == 2
    assert await store.get_record("m-forgotten") is None
    assert [record.getMessage() for record in caplog.records if record.levelname == "WARNING"] == [
        "conversations: record m-forgotten is gone, its thread was forgotten; it was sent in full and its send ledger "
        "is left to expire"
    ]


async def test_a_transient_ledger_read_error_leaves_the_record_deliverable(monkeypatch, delivery_redis, store):
    """A redis blip on the ledger read is NOT a corrupt ledger: it must propagate so the
    sweep re-drives, never terminal-fail a deliverable answer at attempt one."""
    import redis.exceptions

    await create_record(store, answered_channel_record("m-blip", "aaaaaaaaaabbbbbbbbbb"))
    _wire_channel(monkeypatch, ScriptedSendChannel())

    async def _boom(self, message_id):
        raise redis.exceptions.ConnectionError("connection reset")

    monkeypatch.setattr(ledger_module.ChannelSendLedger, "sent_chunks", _boom)

    with pytest.raises(redis.exceptions.ConnectionError):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-blip"), "worker-1", store.settings
        )

    record = await stored_record(store, "m-blip")
    assert record.delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert record.attempts == 1


@pytest.mark.parametrize(
    "entry",
    [
        "{not valid json",
        json.dumps({"chars": 10, "outbound_ids": ["w1-1"], "our_identity": "+15550001111"}),
        json.dumps({"part": 0, "outbound_ids": ["w1-1"], "our_identity": "+15550001111"}),
        json.dumps({"part": 0, "chars": 10, "our_identity": "+15550001111"}),
        json.dumps({"part": 0, "chars": 10, "outbound_ids": ["w1-1"]}),
    ],
    ids=["garbled", "no-part", "no-chars", "no-outbound-ids", "no-identity"],
)
async def test_an_unparseable_ledger_entry_drives_the_record_terminal(monkeypatch, delivery_redis, store, entry):
    """A stored entry that cannot be decoded, or that lacks a field, is a record-shaped fault, not a transient
    one: the record reaches a terminal ``failed`` rather than being re-driven forever."""
    await create_record(store, answered_channel_record("m-garbled", "aaaaaaaaaabbbbbbbbbb"))
    delivery_redis._lists[ConversationsSettings().keyspace.chunk_ledger_key("m-garbled")] = [entry]
    _wire_channel(monkeypatch, ScriptedSendChannel())

    with pytest.raises(ledger_module.LedgerInconsistentError, match="unparseable"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-garbled"), "worker-1", store.settings
        )

    assert (await stored_record(store, "m-garbled")).delivery_status is DeliveryStatus.FAILED
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-garbled") == []


async def test_a_corrupt_ledger_fault_under_a_foreign_lease_spares_the_ledger(monkeypatch, delivery_redis, store):
    """The corrupt-ledger fail path honors the foreign-lease guard: a worker whose lease was
    taken over may not clear the ledger the new holder is resuming from."""
    await create_record(store, answered_channel_record("m-race2", "short"))
    ledger = ChannelSendLedger(ConversationsSettings())
    await ledger.append("m-race2", 99, ["w1-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION)
    # A different worker holds the live lease now.
    assert await store.claim_delivery("m-race2", time.time(), "worker-2", 120) == 1
    _wire_channel(monkeypatch, ScriptedSendChannel())

    with pytest.raises(RuntimeError, match="claims 99 character"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-race2"), "worker-1", store.settings
        )

    # The terminal write is refused (-3) and the holder's ledger survives.
    assert (await stored_record(store, "m-race2")).delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert [c.chars for c in await ledger.sent_chunks("m-race2")] == [99]


async def test_a_chunk_is_ledgered_before_it_is_reverse_indexed(monkeypatch, delivery_redis, store):
    """The load-bearing write order: a crash between the ledger append and the reverse index
    must leave the chunk LEDGERED, so a re-drive resumes after it and never re-sends it.
    Swapping the two calls leaves the sent chunk unledgered and this test goes red."""
    await create_record(store, answered_channel_record("m-order", "aaaaaaaaaabbbbbbbbbb"))
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)
    index_outbound = ConversationRecordStore.index_outbound

    async def _raise_first_time(self, *args, **kwargs):
        raise RuntimeError("crash between the ledger and the reverse index")

    monkeypatch.setattr(ConversationRecordStore, "index_outbound", _raise_first_time)

    with pytest.raises(RuntimeError, match="crash between the ledger"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-order"), "worker-1", store.settings
        )

    # The first chunk went out and was ledgered before the reverse index was attempted.
    assert channel.sends == ["aaaaaaaaaa"]
    monkeypatch.setattr(ConversationRecordStore, "index_outbound", index_outbound)
    assert [c.chars for c in await ChannelSendLedger(ConversationsSettings()).sent_chunks("m-order")] == [CHUNK_CHARS]


async def test_a_whitespace_only_chunk_is_ledgered_and_never_sent(monkeypatch, delivery_redis, store):
    """A hard cut can leave a chunk of pure whitespace, which the channel contract refuses.
    It is accounted in the ledger and skipped, so the send still completes."""
    await create_record(store, answered_channel_record("m-ws", "A" * CHUNK_CHARS + "\n"))
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-ws"), "worker-1", store.settings
    )

    assert channel.sends == ["A" * CHUNK_CHARS]
    assert (await stored_record(store, "m-ws")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_an_answer_over_the_fan_out_cap_is_refused_as_an_error_outcome(monkeypatch, delivery_redis):
    """A huge answer would fan one inbound message out into many billable provider sends.
    Past the cap the whole answer is refused with ONE client-safe reply and a failed record,
    never a partial or truncated fan-out."""
    monkeypatch.setenv("CONVERSATIONS_MAX_OUTBOUND_CHUNKS", "3")
    store = ConversationRecordStore(ConversationsSettings())
    channel = ScriptedSendChannel()
    _wire_channel(monkeypatch, channel)
    # 100 unbreakable characters at width 10 split into 10 chunks, over the cap of 3.
    await create_record(store, answered_channel_record("m-huge", "x" * (10 * CHUNK_CHARS)))

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-huge"), "worker-1", store.settings
    )

    record = await stored_record(store, "m-huge")
    assert record.delivery_status is DeliveryStatus.FAILED
    # Exactly one client-safe notice went out; the answer itself was never fanned out.
    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert record.attempts == 1


async def test_a_partial_send_is_not_refused_when_the_cap_is_lowered_mid_flight(monkeypatch, delivery_redis):
    """The fan-out cap is an ADMISSION gate, not retroactive. A send already partway out —
    two chunks ledgered — must COMPLETE even after an operator lowers max_outbound_chunks
    below the full answer's chunk count: a human has seen part of the answer and it cannot
    be un-sent. Reverting the 'only refuse when nothing sent' gate refuses this record and
    turns this test red."""
    monkeypatch.setenv("CONVERSATIONS_MAX_OUTBOUND_CHUNKS", "3")
    store = ConversationRecordStore(ConversationsSettings())
    # 4 chunks at width 10, over the newly-lowered cap of 3.
    answer = "aaaaaaaaaabbbbbbbbbbccccccccccdddddddddd"
    await create_record(store, answered_channel_record("m-resume", answer))
    ledger = ChannelSendLedger(ConversationsSettings())
    await ledger.append("m-resume", CHUNK_CHARS, ["w1-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION)
    await ledger.append("m-resume", CHUNK_CHARS, ["w1-2"], our_identity="+15550001111", retention_ttl_seconds=RETENTION)

    resuming = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, resuming)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-resume"), "worker-1", store.settings
    )

    # It resumed and finished the remaining chunks — never the client-safe refusal.
    assert resuming.sends == ["cccccccccc", "dddddddddd"]
    record = await stored_record(store, "m-resume")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert sent_ids(record) == ["w1-1", "w1-2", "w2-1", "w2-2"]


# -- every template or form part is held to the channel's own checks before the first chunk ----


class FormFakeChannel(AddressingChannel):
    """Advertises form and template notifications and records the FULL notification of every
    send. ``form_hook`` / ``template_hook``, when set, become the channel's ``validate_form_schema``
    / ``validate_template``; every call to either is recorded in ``hook_calls``."""

    supports_form_notifications = True
    supports_template_notifications = True

    def __init__(self, *, form_hook=None, template_hook=None) -> None:
        self.notifications: list = []
        self.hook_calls: list[tuple] = []
        if form_hook is not None:

            def validate_form_schema(schema, question, option_fields):
                self.hook_calls.append(("form", schema, question, option_fields))
                form_hook(schema, question)

            self.validate_form_schema = validate_form_schema
        if template_hook is not None:

            def validate_template(template):
                self.hook_calls.append(("template", template))
                template_hook(template)

            self.validate_template = validate_template

    @property
    def sends(self) -> list[str]:
        return [notification.message for notification in self.notifications]

    async def notify(self, notification) -> SendOutcome:
        self.notifications.append(notification)
        return self.outcome(notification, [f"out-{len(self.notifications)}"])


_UNDRAWABLE_FORM = {"type": "object", "properties": {"address": {"type": "object"}}}
_DRAWABLE_FORM = {"type": "object", "properties": {"city": {"type": "string"}}}


def _question_limit(limit: int):
    def hook(schema, question):
        if len(question) > limit:
            raise ValueError(f"form question exceeds {limit} characters")

    return hook


def _refuse_reject_parameter(template):
    if template.parameters and "reject" in template.parameters:
        raise ValueError("template parameter 'reject' has no slot on this channel")


async def _assert_refused_before_any_send(store, channel, message_id: str, caplog, *needles: str) -> None:
    assert channel.sends == [outcome_module._ERROR_ANSWER_TEXT]
    assert (await stored_record(store, message_id)).delivery_status is DeliveryStatus.FAILED
    assert await ChannelSendLedger(ConversationsSettings()).sent_chunks(message_id) == []
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(all(needle in line for needle in needles) for line in errors), errors


async def test_a_form_part_outside_the_channel_subset_is_refused_before_any_send(
    monkeypatch, delivery_redis, store, caplog
):
    """A form part the channel cannot draw fails the whole reply before its first chunk: the text
    part before it is never sent, only the uniform notice is, and the log names the property."""
    parts = [AnswerPart(message="hello"), AnswerPart(message="fill this in", schema=_UNDRAWABLE_FORM)]
    await create_record(store, answered_parts_record("m-undrawable", parts))
    channel = FormFakeChannel()
    _wire_channel(monkeypatch, channel)

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.channel_refusal"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-undrawable"), "worker-1", store.settings
        )

    await _assert_refused_before_any_send(store, channel, "m-undrawable", caplog, "part 2", "'address'")


async def test_a_form_part_shown_for_one_date_and_time_in_a_zone_is_refused_before_any_send(
    monkeypatch, delivery_redis, store, caplog
):
    form = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "date-time"},
            "why": {"type": "string", "visibleWhen": {"field": "at", "equals": "2026-07-01T09:30:00Z"}},
        },
    }
    parts = [AnswerPart(message="hello"), AnswerPart(message="when?", schema=form, time_zone="Europe/Paris")]
    await create_record(store, answered_parts_record("m-clock", parts))
    channel = FormFakeChannel()
    _wire_channel(monkeypatch, channel)

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.channel_refusal"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-clock"), "worker-1", store.settings
        )

    await _assert_refused_before_any_send(store, channel, "m-clock", caplog, "part 2", "'why'", "date-time 'at'")


async def test_a_form_part_over_the_channel_hook_limit_is_refused_before_any_send(monkeypatch, delivery_redis, caplog):
    """The channel's own ``validate_form_schema`` limit holds on a conversation part: a question
    over it fails the reply before any chunk, with the hook's message in the log."""
    monkeypatch.setenv("CONVERSATIONS_MAX_MESSAGE_CHARS", '{"twilio": 100}')
    store = ConversationRecordStore(ConversationsSettings())
    parts = [AnswerPart(message="hello"), AnswerPart(message="fill this in", schema=_DRAWABLE_FORM)]
    await create_record(store, answered_parts_record("m-hooklimit", parts))
    channel = FormFakeChannel(form_hook=_question_limit(10))
    _wire_channel(monkeypatch, channel)

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.channel_refusal"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-hooklimit"), "worker-1", store.settings
        )

    await _assert_refused_before_any_send(
        store, channel, "m-hooklimit", caplog, "part 2", "form question exceeds 10 characters"
    )


async def test_the_form_hook_judges_the_final_chunk_that_carries_the_form(monkeypatch, delivery_redis, store):
    """The hook's question is the exact message the schema rides: the part's FINAL chunk at the
    channel's width, so the checked text and the sent text are the same."""
    parts = [AnswerPart(message="fill this in", schema=_DRAWABLE_FORM)]
    await create_record(store, answered_parts_record("m-finalchunk", parts))
    channel = FormFakeChannel(form_hook=lambda schema, question: None)
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-finalchunk"), "worker-1", store.settings
    )

    assert channel.hook_calls == [("form", _DRAWABLE_FORM, " in", frozenset())]
    assert channel.sends == ["fill this", " in"]
    assert channel.notifications[-1].schema == _DRAWABLE_FORM


async def test_an_undrawable_part_notice_is_the_route_reply_texts_error(
    monkeypatch, delivery_redis, store, route_manager
):
    """The notice for an undrawable part is the route's ``reply_texts.error`` when it sets one."""
    spanish = "Lo sentimos, no pudimos entregar la respuesta."
    route_manager.route = _channel_route(reply_texts=reply_texts_in("es", error=spanish), locale="es")
    parts = [AnswerPart(message="hello"), AnswerPart(message="fill this in", schema=_UNDRAWABLE_FORM)]
    await create_record(store, answered_parts_record("m-undrawable-es", parts))
    channel = FormFakeChannel()
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-undrawable-es"), "worker-1", store.settings
    )

    assert channel.sends == [spanish]
    assert (await stored_record(store, "m-undrawable-es")).delivery_status is DeliveryStatus.FAILED


async def test_a_drawable_form_part_is_sent_unchanged(monkeypatch, delivery_redis, store):
    """A form part inside the subset and the hook's limits goes out as before, the schema on its
    final chunk."""
    parts = [AnswerPart(message="hello"), AnswerPart(message="city?", schema=_DRAWABLE_FORM)]
    await create_record(store, answered_parts_record("m-drawable", parts))
    channel = FormFakeChannel(form_hook=_question_limit(10))
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-drawable"), "worker-1", store.settings
    )

    assert channel.sends == ["hello", "city?"]
    assert channel.notifications[0].schema is None
    assert channel.notifications[1].schema == _DRAWABLE_FORM
    assert (await stored_record(store, "m-drawable")).delivery_status is DeliveryStatus.PROVISIONAL


async def test_a_form_parts_moving_dates_are_written_for_its_check_and_its_send(monkeypatch, delivery_redis, store):
    moving = {"type": "object", "properties": {"on": {"type": "string", "format": "date", "maxDate": "today+400"}}}
    await create_record(store, answered_parts_record("m-moving", [AnswerPart(message="when?", schema=moving)]))
    channel = FormFakeChannel(form_hook=lambda schema, question: None)
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-moving"), "worker-1", store.settings
    )

    sent = channel.notifications[0].schema
    assert sent is not None
    assert (date.fromisoformat(sent["properties"]["on"]["maxDate"]) - datetime.now(UTC).date()).days in (399, 400)
    assert channel.hook_calls == [("form", sent, "when?", frozenset())]


async def test_a_hook_fault_that_is_not_a_refusal_propagates_and_leaves_the_record_deliverable(
    monkeypatch, delivery_redis, store
):
    """Only a hook's ``ValueError`` is a refusal. Any other exception propagates like every other
    fault of the send, counted against ``delivery_max_attempts``, and the record is not failed."""

    def broken_hook(schema, question):
        raise RuntimeError("the channel's hook is broken")

    parts = [AnswerPart(message="hello"), AnswerPart(message="city?", schema=_DRAWABLE_FORM)]
    await create_record(store, answered_parts_record("m-hookfault", parts))
    channel = FormFakeChannel(form_hook=broken_hook)
    _wire_channel(monkeypatch, channel)

    with pytest.raises(RuntimeError, match="hook is broken"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-hookfault"), "worker-1", store.settings
        )

    record = await stored_record(store, "m-hookfault")
    assert record.delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert record.attempts == 1
    assert channel.sends == []


async def test_a_template_part_the_channel_cannot_map_is_refused_before_any_send(
    monkeypatch, delivery_redis, store, caplog
):
    """A template part whose parameters the channel's ``validate_template`` refuses fails the
    reply before its first chunk, with the hook's message in the log."""
    template = ChannelTemplate(name="status_update", language="en_US", parameters={"reject": True})
    parts = [AnswerPart(message="hello"), AnswerPart(message="your update is ready", template=template)]
    await create_record(store, answered_parts_record("m-badtemplate", parts))
    channel = FormFakeChannel(template_hook=_refuse_reject_parameter)
    _wire_channel(monkeypatch, channel)

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.channel_refusal"):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-badtemplate"), "worker-1", store.settings
        )

    await _assert_refused_before_any_send(
        store, channel, "m-badtemplate", caplog, "part 2", "template parameter 'reject' has no slot"
    )


async def test_a_template_part_the_hook_accepts_is_sent_unchanged(monkeypatch, delivery_redis, store):
    """A template part the hook accepts goes out with the template on its final chunk, the hook
    called once with that template."""
    template = ChannelTemplate(name="status_update", language="en_US", parameters={"ref": "A-42"})
    parts = [AnswerPart(message="ready", template=template)]
    await create_record(store, answered_parts_record("m-goodtemplate", parts))
    channel = FormFakeChannel(template_hook=_refuse_reject_parameter)
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-goodtemplate"), "worker-1", store.settings
    )

    assert channel.hook_calls == [("template", template)]
    assert channel.sends == ["ready"]
    assert channel.notifications[0].template == template
    assert (await stored_record(store, "m-goodtemplate")).delivery_status is DeliveryStatus.PROVISIONAL


# -- the media a reply's part holds, as the channel's reader fetches it --------

_SERVED = MediaItem(kind=MediaKind.IMAGE, url=MEDIA_ROUTE_PREFIX + "S" * 43)
_EMBEDDED = MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,iVBORw0KGgo=")


class ChoiceFakeChannel(MediaFakeChannel):
    supports_interactive_notifications = True


class PageFakeChannel(ChoiceFakeChannel):
    fetches_media_from_this_deployment = True


async def _reply_with_media(store, message_id: str) -> AnswerPart:
    part = AnswerPart(message="look", media=[_SERVED], header=_EMBEDDED, options=[ReplyOption(text="Ok")])
    await create_record(store, answered_parts_record(message_id, [part]))
    return part


async def test_a_reply_s_media_and_header_leave_as_absolute_references_and_its_record_keeps_them_as_built(
    monkeypatch, delivery_redis, store, fake_client_ctx
):
    set_public_base_url(monkeypatch, "https://box.example")
    monkeypatch.setattr(notify_module, "client_ctx", fake_client_ctx)
    part = await _reply_with_media(store, "m-held")
    channel = ChoiceFakeChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-held"), "worker-1", store.settings
    )

    [sent] = channel.notifications
    assert sent.media[0].url == f"https://box.example{_SERVED.url}"
    assert sent.header.url.startswith(f"https://box.example{MEDIA_ROUTE_PREFIX}")
    record = await stored_record(store, "m-held")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert record.answer_parts == [part]


async def test_a_reply_read_on_this_deployment_is_handed_the_served_references(
    monkeypatch, delivery_redis, store, fake_client_ctx
):
    set_public_base_url(monkeypatch, None)
    monkeypatch.setattr(notify_module, "client_ctx", fake_client_ctx)
    await _reply_with_media(store, "m-page")
    channel = PageFakeChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-page"), "worker-1", store.settings
    )

    [sent] = channel.notifications
    assert sent.media == [_SERVED]
    assert sent.header.url.startswith(MEDIA_ROUTE_PREFIX)


async def test_a_reply_s_held_media_with_no_public_address_is_an_input_refusal(
    monkeypatch, delivery_redis, store, caplog
):
    set_public_base_url(monkeypatch, None)
    await _reply_with_media(store, "m-nobase")
    channel = ChoiceFakeChannel("w1")
    _wire_channel(monkeypatch, channel)

    with caplog.at_level(logging.ERROR):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-nobase"), "worker-1", store.settings
        )

    assert [sent.message for sent in channel.notifications] == [outcome_module._ERROR_ANSWER_TEXT]
    assert (await stored_record(store, "m-nobase")).delivery_status is DeliveryStatus.FAILED
    assert "permanently refused the input" in caplog.text
    assert "a media this platform holds on a channel send requires TAI_PUBLIC_BASE_URL to be set" in caplog.text


# -- the connection a reply's route names --------------------------------------


@pytest.fixture
def connection_reads(monkeypatch, route_manager) -> list[tuple[str, str]]:
    """The route names the connection ``c-1``; every read of it, each one refused."""
    route_manager.route = _channel_route().model_copy(update={"connection_id": "c-1"})
    reads: list[tuple[str, str]] = []

    async def refuse(connection_id: str, owner: str) -> None:
        reads.append((connection_id, owner))
        raise RouteConnectionRefusedError("connection c-1 is not yours")

    monkeypatch.setattr(sends_module, "read_route_connection", refuse)
    return reads


async def test_a_reply_whose_route_s_connection_is_refused_fails_with_nothing_sent(
    monkeypatch, delivery_redis, store, connection_reads, caplog
):
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-refused", "hello"))

    with caplog.at_level(logging.ERROR):
        assert await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-refused"), "worker-1", store.settings
        )

    assert connection_reads == [("c-1", "svc")]
    assert channel.sends == []
    assert (await stored_record(store, "m-refused")).delivery_status is DeliveryStatus.FAILED
    assert "connection c-1 is not yours" in caplog.text


async def test_a_resumed_reply_whose_route_s_connection_is_refused_keeps_what_it_sent(
    monkeypatch, delivery_redis, store, connection_reads
):
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-half", "a" * CHUNK_CHARS + "b" * CHUNK_CHARS))
    ledger = ChannelSendLedger(ConversationsSettings())
    await ledger.append(
        "m-half", CHUNK_CHARS, ["w0-1"], part=0, our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-half"), "worker-1", store.settings
    )

    assert channel.sends == []
    record = await stored_record(store, "m-half")
    assert record.delivery_status is DeliveryStatus.FAILED
    assert sent_ids(record) == ["w0-1"]
    assert await ledger.sent_chunks("m-half") == []


async def test_a_reply_whose_route_is_deleted_goes_out(monkeypatch, delivery_redis, store, route_manager):
    route_manager.route = None
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-noroute", "hello"))

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-noroute"), "worker-1", store.settings
    )

    assert channel.sends == ["hello"]


# -- a reply whose route moved to another account since its turn ----------------

_MOVED_IDENTITY = "+15550009999"


class _TextOnlyChannel(MediaFakeChannel):
    supports_media_notifications = False


@pytest.fixture
def moved_route(monkeypatch, route_manager) -> list[tuple[str, str]]:
    """The route, moved to the connection ``c-2`` of another account; every read of a connection, each one served."""
    route_manager.route = _channel_route().model_copy(update={"connection_id": "c-2", "our_identity": _MOVED_IDENTITY})
    reads: list[tuple[str, str]] = []

    async def serve(connection_id: str, owner: str) -> None:
        reads.append((connection_id, owner))

    monkeypatch.setattr(sends_module, "read_route_connection", serve)
    return reads


async def test_a_reply_goes_out_as_the_account_its_route_answers_for_now(
    monkeypatch, delivery_redis, store, moved_route
):
    channel = MediaFakeChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-moved", "a" * CHUNK_CHARS + "b" * CHUNK_CHARS))

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-moved"), "worker-1", store.settings
    )

    assert moved_route == [("c-2", "svc")]
    assert [sent.sender_identity for sent in channel.notifications] == [_MOVED_IDENTITY, _MOVED_IDENTITY]
    record = await stored_record(store, "m-moved")
    # The record keeps the account the message came to; its sent ids are found under the one they went out as.
    assert record.our_identity == "+15550001111"
    for sent_id in sent_ids(record):
        refs = [
            await store.resolve_message_ref("twilio", identity, record.client_address, sent_id)
            for identity in (_MOVED_IDENTITY, "+15550001111")
        ]
        assert refs == [["m-moved"], []]


async def test_a_reply_whose_route_moved_to_another_channel_fails_with_nothing_sent(
    monkeypatch, delivery_redis, store, route_manager, caplog
):
    route_manager.route = _channel_route().model_copy(update={"door": "channel:telegram", "our_identity": "77"})
    channel = MediaFakeChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-door", "hello"))

    with caplog.at_level(logging.ERROR):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-door"), "worker-1", store.settings
        )

    assert channel.notifications == []
    assert (await stored_record(store, "m-door")).delivery_status is DeliveryStatus.FAILED
    assert "route line answers on channel:telegram now, not on channel:twilio" in caplog.text


async def test_a_resumed_reply_indexes_each_id_under_the_account_its_chunk_went_out_as(
    monkeypatch, delivery_redis, store, moved_route
):
    channel = MediaFakeChannel()
    _wire_channel(monkeypatch, channel)
    await create_record(store, answered_channel_record("m-split", "a" * CHUNK_CHARS + "b" * CHUNK_CHARS))
    await ChannelSendLedger(ConversationsSettings()).append(
        "m-split", CHUNK_CHARS, ["w0-1"], our_identity="+15550001111", retention_ttl_seconds=RETENTION
    )

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-split"), "worker-1", store.settings
    )

    assert [sent.sender_identity for sent in channel.notifications] == [_MOVED_IDENTITY]
    record = await stored_record(store, "m-split")
    [before, after] = sent_ids(record)
    for sent_id, sent_as, other in (
        (before, "+15550001111", _MOVED_IDENTITY),
        (after, _MOVED_IDENTITY, "+15550001111"),
    ):
        assert await store.resolve_message_ref("twilio", sent_as, record.client_address, sent_id) == ["m-split"]
        assert await store.resolve_message_ref("twilio", other, record.client_address, sent_id) == []


async def test_the_notice_of_a_refused_reply_goes_out_as_the_account_its_route_answers_for_now(
    monkeypatch, delivery_redis, store, moved_route
):
    channel = _TextOnlyChannel()
    _wire_channel(monkeypatch, channel)
    parts = [AnswerPart(message="see", media=[MediaItem(kind=MediaKind.IMAGE, url="https://example.com/a.png")])]
    await create_record(store, answered_parts_record("m-notice", parts))

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-notice"), "worker-1", store.settings
    )

    [notice] = channel.notifications
    assert (notice.message, notice.sender_identity) == (outcome_module._ERROR_ANSWER_TEXT, _MOVED_IDENTITY)
    assert moved_route == [("c-2", "svc"), ("c-2", "svc")]


async def test_a_masked_part_is_sent_as_built_and_resumes_where_it_stopped(monkeypatch, delivery_redis, store):
    parts = [masked_part(AnswerPart(message="aaaaaaaaa LINK-ABCD1234")), AnswerPart(message="bbbb")]
    await create_record(store, answered_parts_record("m-masked", parts))
    dying = ScriptedSendChannel("w1", crash_on=3)
    _wire_channel(monkeypatch, dying)
    with pytest.raises(WorkerDiedError):
        await delivery_channel_module._deliver_channel(
            store, await stored_record(store, "m-masked"), "worker-1", store.settings
        )
    assert dying.sends == ["aaaaaaaaa", " LINK-ABCD", "1234"]

    resuming = ScriptedSendChannel("w2")
    _wire_channel(monkeypatch, resuming)
    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-masked"), "worker-1", store.settings
    )

    assert resuming.sends == ["1234", "bbbb"]
    record = await stored_record(store, "m-masked")
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert [(sent.part, sent.chars) for sent in record.sends] == [(0, 9), (0, 10), (0, 4), (1, 4)]
    assert record.answer_parts == parts
    assert "LINK-ABCD1234" not in (record.answer or "")


async def test_a_single_masked_part_is_sent_as_the_plain_answer_it_was_built_as(monkeypatch, delivery_redis, store):
    monkeypatch.setenv("CONVERSATIONS_MAX_MESSAGE_CHARS", '{"twilio": 100}')
    wide = ConversationRecordStore(ConversationsSettings())
    await create_record(
        wide, answered_parts_record("m-one", [masked_part(AnswerPart(message="send LINK-ABCD1234 there"))])
    )
    channel = ScriptedSendChannel("w1")
    _wire_channel(monkeypatch, channel)

    await delivery_channel_module._deliver_channel(wide, await stored_record(wide, "m-one"), "worker-1", wide.settings)

    assert channel.sends == ["send LINK-ABCD1234 there"]


@pytest.mark.parametrize(
    ("fields", "stopped"),
    [
        # A greeting carried by the message's own record, the session's reply still to come.
        ({"reply_pending": True, "target_kind": "session", "target_name": "s-1"}, []),
        # The session's reply, a record of its own.
        (
            {
                "origin": "operator",
                "inbound_text": "",
                "caller_principal": SESSION_REPLY_PRINCIPAL,
                "turn_message_id": "m-asked",
                "target_kind": "session",
                "target_name": "s-1",
            },
            ["m-sign", "m-asked"],
        ),
        # A tool turn's answer, and a parked run's late reply.
        ({"target_kind": "tool", "target_name": "echo"}, ["m-sign"]),
        (
            {
                "origin": "operator",
                "inbound_text": "",
                "caller_principal": "svc",
                "turn_message_id": "m-asked",
                "target_kind": "tool",
                "target_name": "echo",
            },
            ["m-sign"],
        ),
    ],
)
async def test_a_send_stops_the_sign_of_the_message_it_answers(monkeypatch, delivery_redis, store, fields, stopped):
    signs: list[str] = []
    monkeypatch.setattr(working_signal, "stop", signs.append)
    await create_record(store, answered_channel_record("m-sign", "hi").model_copy(update=fields))
    _wire_channel(monkeypatch, ScriptedSendChannel("w1"))

    await delivery_channel_module._deliver_channel(
        store, await stored_record(store, "m-sign"), "worker-1", store.settings
    )

    assert signs == stopped
