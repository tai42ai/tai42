"""An ask's channel delivery is one ``ask`` send record, ended once by its attempt history.

The record is written before the first attempt, completed from the attempt that succeeded, and
otherwise ended ``failed`` when every attempt raised or ``outcome_unknown`` when any attempt may
have reached the participant (a timed-out attempt, or a cancellation while an attempt was in
flight). A reply over the channel is written onto it as ``ask_reply``; an operator answer and an
expiry write nothing. The conversations stores run the real script text on ``fakeredis[lua]``;
the interaction store runs on the interactions fake.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.channels import (
    AnswerClaim,
    AnswerClaimOutcome,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelNotification,
    SendOutcome,
)
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.conversations import ReplyTo, ReplyToStatus, TargetConversationConfig
from tai42_contract.interactions import (
    MEDIA_ROUTE_PREFIX,
    AnswerFormat,
    InteractionRequest,
    InteractionResponse,
    ResumeItem,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_kit.time_testing import park_until, wait_reached
from tai42_kit.utils.state_context import state_context
from tests._fakes.addressing_channels import AddressingChannel

from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.conversations import completion_target, route_connection, working_signal
from tai42_skeleton.conversations import sends as sends_module
from tai42_skeleton.conversations.drawn_replies import DrawnReplies
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import PAIR_CODE_MASK
from tai42_skeleton.conversations.send_models import AskReply, AskSend
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.interactions import InteractionStore, callback_claim, continuation_due, continuation_frame
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.ask import delivery as ask_delivery
from tai42_skeleton.interactions.ask import wait as wait_module
from tai42_skeleton.interactions.ask.session_frames import DeliveryFrames
from tai42_skeleton.interactions.ask.shape import AskShape
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.interactions.callback_claim import _masks_reply
from tai42_skeleton.interactions.session_ask import (
    AnsweredAddress,
    SessionAskPlace,
    deliver_session_ask,
    draft_session_ask,
)
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import interactions as interaction_ops

from .._ask_delivery import delivery_window
from .._deployment_settings import set_public_base_url
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.mcp_surface import remove_every_surface_tool
from .._fakes.principal_rows import principal_rows
from .._interactions_store import configure_interactions_store, wire_ask_client, wire_ask_settings
from .._refused_characters import refused_characters
from ._working_signal_support import CountingChannel, actives, install_app, settle, stop_all
from .conftest import LuaEnv, _channel_route, create_record, keys_naming, past_deadline
from .fetched_media import PICTURE, image

_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_INTERACTION = "i-1"
_GROUP = "g-1"
_CALLER_CONTEXT = StateContext(
    door="api:conversations-messages",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA"}),
    thread=None,
    actor="u-1",
    turn_id="t-1",
)


class _AskChannel(AddressingChannel):
    """A channel whose delivery attempts follow ``script``: ``ok``, ``raise``, ``timeout`` or ``block``.

    ``during`` runs inside each attempt before its step; a ``block`` step sets ``entered`` and waits
    on ``release`` before it answers.
    """

    def __init__(self, *script: str, during=None) -> None:
        self.script = list(script)
        self.calls = 0
        self.during = during
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.calls += 1
        step = self.script.pop(0)
        if self.during is not None:
            await self.during(self.calls)
        if step == "raise":
            raise ChannelDeliveryError(f"transient 503 on attempt {self.calls}", retryable=True)
        if step == "timeout":
            raise TimeoutError
        if step == "block":
            self.entered.set()
            await park_until(self.release)
        return self.outcome(delivery, [f"ask-{self.calls}"])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        raise NotImplementedError


class _KeepingChannel(_AskChannel):
    """A channel that accepts its one delivery and keeps the frame it was handed."""

    fetches_media_from_this_deployment = False

    def __init__(self) -> None:
        super().__init__("ok")
        self.delivered: list[ChannelDelivery] = []

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.delivered.append(delivery)
        return await super().deliver(delivery)


@pytest.fixture
def interactions(monkeypatch, fake_redis, fake_client_ctx):
    """The interaction store, every door that touches it pointed at the one interactions fake."""
    configure_interactions_store(monkeypatch)
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings(delivery_max_attempts=3, delivery_retry_backoff_seconds=0.01)
    wire_ask_client(monkeypatch, fake_client_ctx)
    wire_ask_settings(monkeypatch, settings)
    for module in (callback_claim, continuation_module, continuation_due, interaction_ops):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)

    async def _no_event(**kwargs):
        return None

    monkeypatch.setattr(ask_delivery, "emit_delivery_failed", _no_event)
    return SimpleNamespace(settings=settings, store=InteractionStore(settings.key_prefix), fake=fake_redis)


async def _park(interactions, window: DeadlineWindow, *, expires: bool = False) -> None:
    resumed_on_expiry = {
        "mode": "async",
        "on_expiry": "resume",
        "expiry_at": window.timeout_at,
        "continuation_tool": "resume_tool",
        "continuation_identity": "svc-key",
        "continuation_state_context": _CALLER_CONTEXT,
    }
    request = InteractionRequest(
        interaction_id=_INTERACTION,
        group_id=_GROUP,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=interactions.store.reply_key(_INTERACTION),
        created_at=window.created_at,
        timeout_at=window.timeout_at,
        **(resumed_on_expiry if expires else {}),
    )
    await interactions.store.add(interactions.fake, request, idle_ttl=86400)


async def _ask(
    lua_env: LuaEnv | None,
    interactions,
    channel: _AskChannel,
    *,
    seconds: float = 30,
    sensitive: bool = False,
    expires: bool = False,
    parked: bool = True,
    timed_out: bool = False,
    before=None,
):
    if lua_env is not None:
        await lua_env.manager.put_route(_channel_route())
    window = delivery_window(seconds)
    if parked:
        await _park(interactions, window, expires=expires)
    if before is not None:
        await before()
    frame = ChannelDelivery(
        interaction_id=_INTERACTION,
        question="proceed?",
        answer_format="text",
        sensitive=sensitive,
        callback_url="https://cb.example/api/interactions/callback/tk",
        timeout_at=datetime.now(UTC) - timedelta(seconds=1) if timed_out else window.timeout_at,
    )
    await ask_delivery.deliver_with_retry(
        channel,
        DeliveryFrames(first=frame, fallback=None),
        interactions.store,
        window,
        channel="twilio",
        recipient=_ADDRESS,
        interaction_id=_INTERACTION,
        group=_GROUP,
        question="proceed?",
        sensitive=sensitive,
    )


async def _the_record(lua_env: LuaEnv) -> ConversationRecord:
    message_id = await lua_env.redis.get(lua_env.store.settings.keyspace.ask_send_key(_INTERACTION))
    assert message_id is not None
    record = await lua_env.store.get_record(message_id)
    assert record is not None
    return record


async def _claim(interactions, answer, *, external: bool = False, **medium_ids: str | None) -> AnswerClaim:
    state = await interactions.store.get_state(interactions.fake, _INTERACTION)
    assert state is not None
    if external:
        asked = {"answer_format": AnswerFormat.EXTERNAL, "format_payload": {"url": "https://cb.example/x"}}
        state = state.model_copy(update={"request": state.request.model_copy(update=asked)})
    beside = {"medium_message_id": None, "reply_to_medium_message_id": None, "replies": DrawnReplies(), **medium_ids}
    return await callback_claim.claim_typed_answer(_INTERACTION, state, answer, ticket="tkt", params=None, **beside)


async def _claim_over_the_channel(
    interactions, answer, medium_message_id: str | None = "reply-mid-1", reply_to_medium_message_id: str | None = None
) -> AnswerClaim:
    return await _claim(
        interactions,
        answer,
        medium_message_id=medium_message_id,
        reply_to_medium_message_id=reply_to_medium_message_id,
    )


async def test_an_ask_is_one_ask_record_completed_from_its_outcome_with_its_ask_index(lua_env, interactions):
    seen: list = []

    async def during(call):
        record = await _the_record(lua_env)
        key = lua_env.store.settings.keyspace.status_index_key(DeliveryStatus.SENDING.value)
        seen.append((record, await lua_env.redis.zscore(key, record.message_id), time.time()))

    channel = _AskChannel("ok", during=during)
    await _ask(lua_env, interactions, channel, seconds=30)

    [(sending, score, _)] = seen
    assert sending.delivery_status is DeliveryStatus.SENDING
    assert sending.sent_by == "ask"
    lease = lua_env.store.settings.delivery_claim_lease_seconds
    assert score == pytest.approx(sending.created_at + 30 + lease, abs=1.0)
    record = await _the_record(lua_env)
    assert record.message_id == sending.message_id
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert [sent.provider_message_ids for sent in record.sends] == [["ask-1"]]
    assert record.ask == AskSend(
        interaction_id=_INTERACTION, answer_format="text", sensitive=False, attempts=1, timed_out_attempts=[]
    )
    assert record.thread_id == route_thread_id("line", _ADDRESS)


async def test_a_stranded_ask_never_claims_a_count_of_attempts(lua_env, interactions, monkeypatch):
    """An attempt went out and its end was never written: the count is unknown, while sending, settled and answered."""

    async def _stopped(*args, **kwargs):
        return None

    monkeypatch.setattr(sends_module, "_complete", _stopped)
    channel = _AskChannel("ok")
    await _ask(lua_env, interactions, channel)
    assert channel.calls == 1

    seen = [await _the_record(lua_env)]
    await past_deadline(lua_env, seen[0].message_id)
    await lua_env.store.settle_due_sends()
    seen.append(await _the_record(lua_env))
    assert (await _claim_over_the_channel(interactions, "yes")).outcome is AnswerClaimOutcome.ANSWERED
    seen.append(await _the_record(lua_env))

    assert [record.delivery_status for record in seen] == [
        DeliveryStatus.SENDING,
        DeliveryStatus.OUTCOME_UNKNOWN,
        DeliveryStatus.DELIVERED,
    ]
    for record in seen:
        ask = record.view()["ask"]
        assert isinstance(ask, dict)
        assert (ask["attempts"], ask["timed_out_attempts"]) == (None, None)
        assert record.view()["attempts"] is None


async def test_an_ask_whose_every_attempt_raises_ends_one_failed_record(lua_env, interactions):
    channel = _AskChannel("raise", "raise", "raise")

    with pytest.raises(ChannelDeliveryError, match="attempt 3"):
        await _ask(lua_env, interactions, channel)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.FAILED
    assert "attempt 3" in (record.error or "")
    assert record.ask is not None
    assert record.ask.attempts == 3
    assert record.ask.timed_out_attempts == []


async def test_an_ask_that_timed_out_then_succeeded_is_completed_and_warns_of_a_duplicate(
    lua_env, interactions, caplog
):
    channel = _AskChannel("timeout", "ok")

    with caplog.at_level(logging.WARNING):
        await _ask(lua_env, interactions, channel)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.PROVISIONAL
    assert [sent.provider_message_ids for sent in record.sends] == [["ask-2"]]
    assert record.ask is not None
    assert record.ask.attempts == 2
    assert record.ask.timed_out_attempts == [1]
    assert any(record.message_id in message and "more than once" in message for message in caplog.messages)


@pytest.mark.parametrize("script", [("raise", "raise", "timeout"), ("timeout", "raise", "raise")])
async def test_an_ask_with_a_timed_out_attempt_and_no_success_ends_outcome_unknown(
    script, lua_env, interactions, caplog
):
    channel = _AskChannel(*script)

    with caplog.at_level(logging.WARNING), pytest.raises(ChannelDeliveryError):
        await _ask(lua_env, interactions, channel)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.OUTCOME_UNKNOWN
    assert record.ask is not None
    assert record.ask.timed_out_attempts == [script.index("timeout") + 1]
    assert any(record.message_id in message and "may have received" in message for message in caplog.messages)


class _PublishedSleep:
    """The delivery module's ``asyncio`` whose ``sleep`` publishes its entry: ``entered`` is set as a backoff begins."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def sleep(self, delay: float) -> None:
        self.entered.set()
        await asyncio.sleep(delay)

    def __getattr__(self, name: str):
        return getattr(asyncio, name)


async def _cancel(task: asyncio.Task, until) -> None:
    await until()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_cancellation_while_an_attempt_is_in_flight_ends_outcome_unknown(lua_env, interactions):
    channel = _AskChannel("block")
    task = asyncio.ensure_future(_ask(lua_env, interactions, channel))

    await _cancel(task, channel.entered.wait)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.OUTCOME_UNKNOWN
    assert record.ask is not None
    assert record.ask.timed_out_attempts == []
    assert "in flight" in (record.error or "")


@pytest.mark.parametrize(
    ("first", "status", "timed_out"),
    [("raise", DeliveryStatus.FAILED, []), ("timeout", DeliveryStatus.OUTCOME_UNKNOWN, [1])],
)
async def test_a_cancellation_in_the_backoff_ends_by_the_attempt_history(
    first, status, timed_out, lua_env, interactions, monkeypatch, caplog
):
    slow = interactions.settings.model_copy(update={"delivery_retry_backoff_seconds": 30})
    wire_ask_settings(monkeypatch, slow)
    channel = _AskChannel(first, "ok")
    backoff = _PublishedSleep()
    monkeypatch.setattr(ask_delivery, "asyncio", backoff)
    task = asyncio.ensure_future(_ask(lua_env, interactions, channel, seconds=600))

    with caplog.at_level(logging.WARNING):
        await _cancel(task, lambda: wait_reached(backoff.entered, "the ask's retry backoff"))

    assert channel.calls == 1
    record = await _the_record(lua_env)
    assert record.delivery_status is status
    assert record.ask is not None
    assert record.ask.attempts == 1
    assert record.ask.timed_out_attempts == timed_out
    if timed_out:
        assert any(record.message_id in message and "may have received" in message for message in caplog.messages)


@refused_characters
async def test_an_ask_cancelled_in_its_backoff_ends_failed_with_the_characters_a_store_refuses_replaced(
    text, held, lua_env, interactions, monkeypatch
):
    class _Refusing(_AskChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            raise ChannelDeliveryError(text, retryable=True)

    backoff = _PublishedSleep()
    monkeypatch.setattr(ask_delivery, "asyncio", backoff)
    task = asyncio.ensure_future(_ask(lua_env, interactions, _Refusing(), seconds=600))
    await _cancel(task, lambda: wait_reached(backoff.entered, "the ask's retry backoff"))

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.FAILED
    assert record.error == f"ChannelDeliveryError: {held}; the ask was then cancelled (CancelledError)"


async def test_an_ask_past_its_timeout_whose_question_is_gone_ends_failed_with_nothing_sent(lua_env, interactions):
    channel = _AskChannel("ok")

    await _ask(lua_env, interactions, channel, parked=False, timed_out=True)

    record = await _the_record(lua_env)
    assert channel.calls == 0
    assert record.delivery_status is DeliveryStatus.FAILED
    assert "already timed out" in (record.error or "")
    assert record.sends == []
    assert record.ask == AskSend(
        interaction_id=_INTERACTION, answer_format="text", sensitive=False, attempts=0, timed_out_attempts=[]
    )


async def test_an_ask_past_its_timeout_answered_first_ends_failed_with_nothing_sent(lua_env, interactions):
    channel = _AskChannel("ok")

    async def answer_first():
        state = await interactions.store.get_state(interactions.fake, _INTERACTION)
        assert state is not None
        assert (await _claim_over_the_channel(interactions, "yes")).outcome is AnswerClaimOutcome.ANSWERED

    await _ask(lua_env, interactions, channel, timed_out=True, before=answer_first)

    record = await _the_record(lua_env)
    assert channel.calls == 0
    assert record.delivery_status is DeliveryStatus.FAILED
    assert record.ask_reply is None
    assert record.ask is not None
    assert record.ask.attempts == 0


async def test_a_reply_that_landed_before_the_last_attempt_failed_ends_delivered(lua_env, interactions):
    statuses: list[DeliveryStatus] = []

    async def during(call):
        if call == 3:
            claim = await _claim_over_the_channel(interactions, "yes")
            assert claim.outcome is AnswerClaimOutcome.ANSWERED
        statuses.append((await _the_record(lua_env)).delivery_status)

    channel = _AskChannel("raise", "raise", "raise", during=during)
    await _ask(lua_env, interactions, channel)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.error is None
    assert record.ask_reply is not None
    assert record.ask_reply.answer == "yes"
    assert record.ask_reply.medium_message_id == "reply-mid-1"
    assert DeliveryStatus.FAILED not in statuses


async def test_an_operator_answer_writes_nothing_to_the_ask_record(lua_env, interactions):
    channel = _AskChannel("raise", "raise", "raise")
    with pytest.raises(ChannelDeliveryError):
        await _ask(lua_env, interactions, channel)
    failed = await _the_record(lua_env)
    await interactions.store.add(
        interactions.fake,
        InteractionRequest(
            interaction_id=_INTERACTION,
            group_id=_GROUP,
            question="proceed?",
            answer_format=AnswerFormat.TEXT,
            reply_to=interactions.store.reply_key(_INTERACTION),
            created_at=datetime.now(UTC),
            timeout_at=datetime.now(UTC) + timedelta(minutes=5),
        ),
        idle_ttl=86400,
    )

    with bound_caller_identity("operator", is_admin=True):
        answered = await interaction_ops.answer_interaction(_INTERACTION, "yes")
    assert answered == {
        "interaction_id": _INTERACTION,
        "status": "answered",
    }

    after = await _the_record(lua_env)
    assert after == failed
    assert after.delivery_status is DeliveryStatus.FAILED
    assert after.ask_reply is None


async def test_an_operator_answer_leaves_a_provisional_ask_record_provisional(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    sent = await _the_record(lua_env)

    with bound_caller_identity("operator", is_admin=True):
        await interaction_ops.answer_interaction(_INTERACTION, "yes")

    after = await _the_record(lua_env)
    assert after == sent
    assert after.delivery_status is DeliveryStatus.PROVISIONAL


@pytest.mark.parametrize("script", [("raise", "raise", "raise"), ("raise", "raise", "timeout")])
async def test_a_reply_after_the_ask_ended_without_an_outcome_moves_it_to_delivered(script, lua_env, interactions):
    with pytest.raises(ChannelDeliveryError):
        await _ask(lua_env, interactions, _AskChannel(*script))
    ended = await _the_record(lua_env)
    assert ended.error is not None

    reply = AskReply(answer="yes", medium_message_id="reply-mid-1", answered_at=datetime.now(UTC))
    assert await lua_env.store.record_ask_reply(_INTERACTION, reply, _masks_reply) == ("recorded", ended.message_id)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.error is None
    assert record.ask_reply == reply


async def test_a_reply_on_a_provisional_ask_moves_it_to_delivered(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))

    claim = await _claim_over_the_channel(interactions, "yes")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.ask_reply is not None
    assert record.ask_reply.answer == "yes"
    assert await lua_env.store.resolve_message_ref("twilio", _IDENTITY, _ADDRESS, "reply-mid-1") == [record.message_id]


@pytest.mark.parametrize("script", [("raise", "raise", "raise"), ("ok",)])
async def test_a_reply_on_a_sending_ask_is_kept_and_its_end_writes_delivered(script, lua_env, interactions):
    async def during(call):
        if call == len(script):
            reply = AskReply(answer="yes", medium_message_id=None, answered_at=datetime.now(UTC))
            outcome, _ = await lua_env.store.record_ask_reply(_INTERACTION, reply, _masks_reply)
            assert outcome == "recorded"
            assert (await _the_record(lua_env)).delivery_status is DeliveryStatus.SENDING

    channel = _AskChannel(*script, during=during)
    if script[-1] == "raise":
        with pytest.raises(ChannelDeliveryError):
            await _ask(lua_env, interactions, channel)
    else:
        await _ask(lua_env, interactions, channel)

    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.error is None
    assert record.ask_reply is not None


async def test_an_external_reply_claimed_at_the_callback_door_sets_ask_reply(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))

    claim = await _claim(interactions, {"ok": 1}, external=True)

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.ask_reply is not None
    assert record.ask_reply.answer == {"ok": 1}
    assert record.ask_reply.medium_message_id is None


@pytest.mark.parametrize("sensitive", [True, False])
async def test_a_reply_to_a_sensitive_ask_is_recorded_without_its_body(sensitive, lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"), sensitive=sensitive)

    claim = await _claim_over_the_channel(interactions, "s3cret-reply")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    record = await _the_record(lua_env)
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.ask is not None
    assert record.ask.sensitive is sensitive
    assert record.ask_reply is not None
    assert record.ask_reply.medium_message_id == "reply-mid-1"
    body = None if sensitive else "s3cret-reply"
    assert record.ask_reply.answer == body
    page, unreadable = await lua_env.store.search_route_messages("line", limit=10, q="s3cret-reply")
    assert unreadable == 0
    assert [found.message_id for found in page.records] == ([] if sensitive else [record.message_id])
    assert ("s3cret-reply" in json.dumps(record.view())) is not sensitive
    assert ("s3cret-reply" in json.dumps(record.caller_view())) is not sensitive
    assert record.caller_view()["ask_reply"] == {"answer": body, "reply_to": None}
    [referenced] = await lua_env.store.resolve_message_ref("twilio", _IDENTITY, _ADDRESS, "reply-mid-1")
    quoted = await lua_env.store.get_record(referenced)
    assert quoted is not None
    assert quoted.ask_reply is not None
    assert quoted.ask_reply.answer == body


async def test_a_channel_reply_carries_its_medium_id_onto_the_stored_response(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))

    claim = await _claim_over_the_channel(interactions, "yes")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    answered = await interactions.store.get_state(interactions.fake, _INTERACTION)
    assert answered is not None
    assert answered.response is not None
    assert answered.response.medium_message_id == "reply-mid-1"


async def test_a_channel_reply_carries_both_its_medium_ids_onto_the_stored_response(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))

    claim = await _claim_over_the_channel(interactions, "yes", reply_to_medium_message_id="ask-1")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    state = await interactions.store.get_state(interactions.fake, _INTERACTION)
    assert state is not None
    assert state.response is not None
    assert state.response.medium_message_id == "reply-mid-1"
    assert state.response.reply_to_medium_message_id == "ask-1"


@pytest.mark.parametrize("sensitive", [True, False])
async def test_a_reply_quoting_the_ask_records_the_quote_on_its_ask_reply(sensitive, lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"), sensitive=sensitive)

    claim = await _claim_over_the_channel(interactions, "yes", reply_to_medium_message_id="ask-1")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    record = await _the_record(lua_env)
    assert record.ask_reply is not None
    quote = ReplyTo(message_id="ask-1", status=ReplyToStatus.FOUND, text="proceed?")
    assert record.ask_reply.reply_to == quote
    caller_reply = record.caller_view()["ask_reply"]
    assert isinstance(caller_reply, dict)
    assert caller_reply["reply_to"] == quote.model_dump(mode="json")


async def _seed_quoted(lua_env: LuaEnv) -> None:
    """Record, in the ask's thread, an inbound message ``mid-quoted`` whose text a reply can quote."""
    asked = await _the_record(lua_env)
    now = time.time()
    quoted = asked.model_copy(
        update={
            "message_id": "m-quoted",
            "origin": "client",
            "sent_by": None,
            "ask": None,
            "sends": [],
            "inbound_text": "the words quoted back",
            "inbound_message_id": "mid-quoted",
            "answer_status": "answered",
            "answer": "noted",
            "delivery_status": DeliveryStatus.DELIVERED,
            "created_at": now,
            "updated_at": now,
        }
    )
    await create_record(lua_env.store, quoted)


async def _quoting_answer_recorded(interactions) -> None:
    """Claim the ask with a reply quoting ``mid-quoted`` in the interaction store alone, so the
    waiter can wake before the ask record's ``ask_reply`` is written."""
    response = InteractionResponse(
        interaction_id=_INTERACTION,
        answer="yes",
        answered_by="participant",
        answered_at=datetime.now(UTC),
        medium_message_id="mid-reply",
        reply_to_medium_message_id="mid-quoted",
    )
    assert await interactions.store.record_answer(interactions.fake, response, _GROUP, reply_ttl=60)


async def _await_the_answer(interactions):
    return await wait_module.await_answer(
        interactions.store,
        delivery_window(5),
        interaction_id=_INTERACTION,
        group=_GROUP,
        reply_key=interactions.store.reply_key(_INTERACTION),
        question="proceed?",
        sensitive=False,
    )


_QUOTED = ReplyTo(message_id="mid-quoted", status=ReplyToStatus.FOUND, text="the words quoted back")
_UNREACHABLE = ReplyTo(message_id="mid-quoted", status=ReplyToStatus.NOT_FOUND, text=None)


async def test_a_waiter_woken_before_the_ask_reply_is_written_still_reads_the_quote(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    await _seed_quoted(lua_env)
    await _quoting_answer_recorded(interactions)

    answered = await _await_the_answer(interactions)

    assert answered.answer == "yes"
    assert answered.reply_to == _QUOTED
    assert (await _the_record(lua_env)).ask_reply is None


async def test_a_sync_ask_answered_through_the_door_frames_the_answers_message(lua_env, interactions, monkeypatch):
    """The reply's medium id is the conversation's newest inbound before the claim wakes the waiter."""
    channel = CountingChannel()
    install_app(monkeypatch, channel)

    async def _target(route_name: str, client_address: str):
        return completion_target.CompletionTarget(_channel_route(our_identity=_IDENTITY), _ADDRESS)

    monkeypatch.setattr(completion_target, "resolve_completion_target", _target)
    await _ask(lua_env, interactions, _AskChannel("ok"))
    newest_at_claim: list[str | None] = []
    record_answer = InteractionStore.record_answer

    async def _record_answer(*args, **kwargs):
        newest_at_claim.append(await lua_env.store.newest_inbound_message_id("twilio", _IDENTITY, _ADDRESS))
        return await record_answer(*args, **kwargs)

    monkeypatch.setattr(InteractionStore, "record_answer", _record_answer)

    async def _sync_ask() -> None:
        await _await_the_answer(interactions)
        working_signal.question_answered("run-1", _INTERACTION)

    try:
        with working_signal.hold("run-1", route_name="line", client_address=_ADDRESS):
            working_signal.question_sent("run-1", _INTERACTION)
            waiter = asyncio.create_task(_sync_ask())
            await settle()
            assert channel.calls == []

            claim = await _claim_over_the_channel(interactions, "yes", medium_message_id="M-9")
            await waiter
            await settle()

            assert claim.outcome is AnswerClaimOutcome.ANSWERED
            assert newest_at_claim == ["M-9"]
            assert actives(channel)[0] == (True, _ADDRESS, "M-9")
    finally:
        await stop_all()


async def test_a_sync_ask_whose_thread_is_forgotten_while_it_waits_quotes_not_found(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    await _seed_quoted(lua_env)
    await lua_env.store.drop_thread("line", route_thread_id("line", _ADDRESS))
    await _quoting_answer_recorded(interactions)

    answered = await _await_the_answer(interactions)

    assert answered.answer == "yes"
    assert answered.reply_to == _UNREACHABLE


async def test_a_thread_forgotten_between_the_waiters_wake_and_its_read_quotes_not_found(
    lua_env, interactions, monkeypatch
):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    await _seed_quoted(lua_env)
    await _quoting_answer_recorded(interactions)
    resolve = wait_module.resolve_ask_reply_to

    async def _forget_then_read(interaction_id: str, medium_message_id: str) -> ReplyTo:
        await lua_env.store.drop_thread("line", route_thread_id("line", _ADDRESS))
        return await resolve(interaction_id, medium_message_id)

    monkeypatch.setattr(wait_module, "resolve_ask_reply_to", _forget_then_read)

    answered = await _await_the_answer(interactions)

    assert answered.reply_to == _UNREACHABLE


async def test_the_interaction_store_keeps_the_quoted_id_and_never_the_quoted_text(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    await _seed_quoted(lua_env)

    claim = await _claim_over_the_channel(interactions, "yes", reply_to_medium_message_id="mid-quoted")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    record = await _the_record(lua_env)
    assert record.ask_reply is not None
    assert record.ask_reply.reply_to == ReplyTo(
        message_id="mid-quoted", status=ReplyToStatus.FOUND, text="the words quoted back"
    )
    fake = interactions.fake
    stored = json.dumps(
        [fake._hashes, fake._strings, fake._lists, fake._streams, sorted(map(sorted, fake._sets.values()))],
        default=str,
    )
    assert "mid-quoted" in stored
    assert "the words quoted back" not in stored


async def test_a_reply_quoting_nothing_records_no_quote(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))

    assert (await _claim_over_the_channel(interactions, "yes")).outcome is AnswerClaimOutcome.ANSWERED

    record = await _the_record(lua_env)
    assert record.ask_reply is not None
    assert record.ask_reply.reply_to is None


async def test_a_store_fault_resolving_the_quote_leaves_the_won_claim_answered(
    lua_env, interactions, monkeypatch, caplog
):
    await _ask(lua_env, interactions, _AskChannel("ok"))

    async def _broken(*args, **kwargs):
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(lua_env.store, "resolve_message_ref", _broken)
    with caplog.at_level(logging.ERROR):
        claim = await _claim_over_the_channel(interactions, "yes", reply_to_medium_message_id="ask-1")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    assert "ask reply for interaction i-1 not recorded" in caplog.text
    record = await _the_record(lua_env)
    assert record.ask_reply is None


@asynccontextmanager
async def _resume_tool_app():
    from tai42_skeleton.app import instance

    await remove_every_surface_tool()
    try:
        manifest = Manifest.model_validate(
            {"tools": [{"title": "resume", "module": "tests.app._fixtures.resume_tool"}]}
        )
        async with instance.app.app_context(manifest):
            with state_context(_CALLER_CONTEXT):
                yield
    finally:
        await remove_every_surface_tool()


async def test_a_caller_resume_writes_nothing_to_any_send_record(lua_env, interactions, monkeypatch, fake_client_ctx):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    monkeypatch.setattr(visit_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: interactions.settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)

    @asynccontextmanager
    async def _no_identity(identity, *, bound_fingerprint="", door, owner=None):
        yield

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _no_identity)
    now = datetime.now(UTC)
    await interactions.store.add(
        interactions.fake,
        InteractionRequest(
            interaction_id="c-1",
            group_id="g-2",
            question="proceed?",
            answer_format=AnswerFormat.FREE,
            reply_to=interactions.store.reply_key("c-1"),
            created_at=now,
            timeout_at=now + timedelta(minutes=60),
            mode="async",
            to="caller",
            continuation_tool="resume_tool",
            continuation_identity="svc-key",
            continuation_state_context=_CALLER_CONTEXT,
            expiry_at=now + timedelta(minutes=60),
        ),
        idle_ttl=86400,
        to="caller",
    )

    async def _no_reply(*args, **kwargs):
        raise AssertionError("a caller resume wrote an ask reply")

    monkeypatch.setattr(lua_env.store, "record_ask_reply", _no_reply)
    before = {key: await lua_env.redis.dump(key) for key in await lua_env.redis.keys("*")}

    async with _resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="c-1", payload={"value": 1})],
            start=None,
            extras={},
        )

    assert outcome.action == "resumed"
    assert {key: await lua_env.redis.dump(key) for key in await lua_env.redis.keys("*")} == before


def _ask_record(**update) -> dict:
    now = time.time()
    fields = {
        "message_id": "m-1",
        "route_name": "line",
        "door": "channel:twilio",
        "thread_id": route_thread_id("line", _ADDRESS),
        "client_address": _ADDRESS,
        "our_identity": _IDENTITY,
        "origin": "send",
        "sent_by": "ask",
        "inbound_text": "",
        "answer_status": "answered",
        "answer": "proceed?",
        "delivery_status": DeliveryStatus.DELIVERED,
        "ask": AskSend(interaction_id=_INTERACTION, answer_format="text", sensitive=False, attempts=1),
        "ask_reply": AskReply(answer="yes", answered_at=datetime.now(UTC)),
        "created_at": now,
        "updated_at": now,
    }
    fields.update(update)
    return fields


@pytest.mark.parametrize("status", [DeliveryStatus.FAILED, DeliveryStatus.OUTCOME_UNKNOWN])
def test_an_ask_reply_is_refused_on_a_record_that_ended_without_an_outcome(status):
    with pytest.raises(ValidationError, match="ask_reply"):
        ConversationRecord(**_ask_record(delivery_status=status, error="it failed"))


def test_a_sensitive_ask_refuses_a_reply_body():
    sensitive = AskSend(interaction_id=_INTERACTION, answer_format="text", sensitive=True, attempts=1)
    with pytest.raises(ValidationError, match="sensitive"):
        ConversationRecord(**_ask_record(ask=sensitive))
    ConversationRecord(**_ask_record(ask=sensitive, ask_reply=AskReply(answer=None, answered_at=datetime.now(UTC))))


async def test_an_ask_abandoned_when_its_window_ran_out_writes_nothing_to_its_record(lua_env, interactions):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    sent = await _the_record(lua_env)

    assert await ask_delivery.prune(interactions.store, _INTERACTION, _GROUP) == "pruned"

    assert await _the_record(lua_env) == sent


async def test_an_async_ask_resolved_by_expiry_writes_nothing_to_its_record(lua_env, interactions, monkeypatch):
    dispatched: list = []
    monkeypatch.setattr(reaper_module, "interactions_settings", lambda: interactions.settings)
    monkeypatch.setattr(reaper_module, "dispatch_continuation", lambda *args: dispatched.append(args))

    async def _no_event(*args, **kwargs):
        return None

    monkeypatch.setattr(reaper_module, "_emit_ask_expired_unanswered", _no_event)
    await _ask(lua_env, interactions, _AskChannel("ok"), expires=True)
    sent = await _the_record(lua_env)
    state = await interactions.store.get_state(interactions.fake, _INTERACTION)
    assert state is not None
    assert state.request.expiry_at is not None

    resolved = await reaper_module._reap_one_expired_park(
        interactions.fake, interactions.store, _INTERACTION, state.request.expiry_at + timedelta(seconds=1)
    )

    assert resolved
    assert len(dispatched) == 1
    assert await _the_record(lua_env) == sent


async def test_with_no_conversations_store_an_ask_still_delivers_and_its_reply_is_claimed(no_store, interactions):
    channel = _AskChannel("ok")

    await _ask(None, interactions, channel)

    assert channel.calls == 1
    claim = await _claim_over_the_channel(interactions, "yes")
    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    state = await interactions.store.get_state(interactions.fake, _INTERACTION)
    assert state is not None
    assert state.status == "answered"
    assert no_store == []


async def test_an_ask_forgotten_in_its_retry_loop_is_deleted_by_its_end_and_a_later_reply_writes_nothing(
    lua_env, interactions, caplog
):
    seen: dict = {}

    async def during(call):
        if call == 1:
            seen["mid"] = (await _the_record(lua_env)).message_id
            await lua_env.store.drop_thread("line", route_thread_id("line", _ADDRESS))
            assert await lua_env.redis.get(lua_env.store.settings.keyspace.ask_send_key(_INTERACTION)) == seen["mid"]
        if call == 2:
            assert await lua_env.redis.get(lua_env.store.settings.keyspace.ask_send_key(_INTERACTION)) == seen["mid"]

    with caplog.at_level(logging.WARNING):
        await _ask(lua_env, interactions, _AskChannel("raise", "ok", during=during))

    mid = seen["mid"]
    assert await lua_env.redis.exists(lua_env.store.settings.keyspace.record_key(mid)) == 0
    assert await lua_env.redis.exists(lua_env.store.settings.keyspace.ask_send_key(_INTERACTION)) == 0
    assert await keys_naming(lua_env, mid) == set()
    assert any(mid in message and "forgotten" in message for message in caplog.messages)

    claim = await _claim_over_the_channel(interactions, "yes")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    assert await lua_env.redis.exists(lua_env.store.settings.keyspace.record_key(mid)) == 0
    assert await keys_naming(lua_env, mid) == set()


async def test_a_reply_whose_ask_record_is_gone_is_a_warning_naming_the_interaction_and_the_record(
    lua_env, interactions, caplog
):
    await _ask(lua_env, interactions, _AskChannel("ok"))
    record = await _the_record(lua_env)
    await lua_env.redis.delete(lua_env.store.settings.keyspace.record_key(record.message_id))

    with caplog.at_level(logging.WARNING):
        claim = await _claim_over_the_channel(interactions, "yes")

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    assert any(
        _INTERACTION in message and record.message_id in message and "gone" in message for message in caplog.messages
    )


async def test_an_asks_send_record_is_found_gone_or_unknown(lua_env, interactions):
    assert await lua_env.store.ask_send_record(_INTERACTION) == (None, None)

    await _ask(lua_env, interactions, _AskChannel("ok"))
    record = await _the_record(lua_env)
    assert await lua_env.store.ask_send_record(_INTERACTION) == (record.message_id, record)

    await lua_env.redis.delete(lua_env.store.settings.keyspace.record_key(record.message_id))
    assert await lua_env.store.ask_send_record(_INTERACTION) == (record.message_id, None)


async def _session_ask(lua_env: LuaEnv, monkeypatch, channel: _AskChannel, shape: AskShape, answer_format: str) -> str:
    """Raise and deliver the session ``s-1``'s ask over ``channel`` on the route ``line``; returns its id."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.instance import app as skeleton_app

    principal_rows(monkeypatch, {"alice": "human"})
    place = SessionAskPlace(
        session_id="s-1",
        owner="alice",
        identity="svc-key",
        fingerprint="",
        state_context=None,
        address=AnsweredAddress("twilio", _ADDRESS, _IDENTITY, "line"),
    )
    skeleton_app._channel_registry.reset()
    try:
        with tai42_app.bound(skeleton_app):
            tai42_app.channels.register("twilio", channel)
            draft = await draft_session_ask(
                place,
                shape,
                answer_format=answer_format,
                schema=None,
                verifier=None,
                expiry_at=datetime.now(UTC) + timedelta(minutes=5),
            )
            with bound_caller_identity("svc-key"):
                prepared = await draft.persist()
            await deliver_session_ask(prepared, "s-1")
    finally:
        skeleton_app._channel_registry.reset()
    return draft.interaction_id


async def _record_of_ask(lua_env: LuaEnv, interaction_id: str) -> ConversationRecord:
    message_id = await lua_env.redis.get(lua_env.store.settings.keyspace.ask_send_key(interaction_id))
    assert message_id is not None
    record = await lua_env.store.get_record(message_id)
    assert record is not None
    return record


async def test_a_session_s_ask_names_the_session_as_its_own_output_and_no_turn(lua_env, interactions, monkeypatch):
    await lua_env.manager.put_route(_channel_route())

    asked = await _session_ask(lua_env, monkeypatch, _AskChannel("ok"), AskShape(question="proceed?"), "text")

    record = await _record_of_ask(lua_env, asked)
    assert (record.sent_by, record.answer) == ("ask", "proceed?")
    assert (record.target_kind, record.target_name, record.turn_message_id) == ("session", "s-1", None)


async def test_a_structured_ask_with_no_question_is_sent_and_recorded_as_its_payload_s_text(
    lua_env, interactions, monkeypatch
):
    await lua_env.manager.put_route(_channel_route())
    channel = _KeepingChannel()

    shape = AskShape(question="", payload={"intent": "approve", "amount": 3})
    asked = await _session_ask(lua_env, monkeypatch, channel, shape, "free")

    [frame] = channel.delivered
    assert (frame.answer_format, frame.question) == ("text", '{"intent": "approve", "amount": 3}')
    assert (await _record_of_ask(lua_env, asked)).answer == frame.question


@pytest.mark.parametrize(
    ("from_this_deployment", "base"), [(False, "https://cb.example"), (True, "")], ids=["a-vendor", "a-served-page"]
)
async def test_a_question_s_picture_is_kept_as_the_platform_s_and_sent_as_the_channel_s_reader_fetches_it(
    from_this_deployment, base, lua_env, interactions, monkeypatch, fake_client_ctx
):
    monkeypatch.setattr(notify_module, "client_ctx", fake_client_ctx)
    await lua_env.manager.put_route(_channel_route())
    channel = _KeepingChannel()
    channel.fetches_media_from_this_deployment = from_this_deployment
    picture = image(f"data:image/png;base64,{base64.b64encode(PICTURE).decode('ascii')}")

    asked = await _session_ask(lua_env, monkeypatch, channel, AskShape(question="this one?", media=[picture]), "text")

    state = await interactions.store.get_state(interactions.fake, asked)
    assert state is not None
    [kept] = state.request.media
    assert kept.url.startswith(MEDIA_ROUTE_PREFIX)
    [frame] = channel.delivered
    assert [item.url for item in frame.media or []] == [base + kept.url]
    [part] = (await _record_of_ask(lua_env, asked)).answer_parts or []
    assert part.media == [kept]


async def test_a_refused_connection_of_the_ask_s_route_ends_the_question_and_fails_its_record(
    lua_env, interactions, monkeypatch
):
    async def _refused(connection_id: str, principal: str) -> Any:
        raise ConnectionRefusedByResolverError("reconnect the account")

    async def _standing(connection_id: str) -> None:
        return None

    monkeypatch.setattr(route_connection, "resolve_named_connection", _refused)
    monkeypatch.setattr(route_connection, "load_connection", _standing)
    await lua_env.manager.put_route(_channel_route().model_copy(update={"connection_id": "conn-1"}))
    channel = _KeepingChannel()

    with pytest.raises(ChannelDeliveryError, match="reconnect the account") as caught:
        await _session_ask(lua_env, monkeypatch, channel, AskShape(question="proceed?", interaction_id="i-9"), "text")

    assert caught.value.retryable is False
    assert channel.delivered == []
    assert await interactions.store.get_state(interactions.fake, "i-9") is None
    record = await _record_of_ask(lua_env, "i-9")
    assert record.delivery_status is DeliveryStatus.FAILED
    assert "reconnect the account" in (record.error or "")


async def _multichannel(lua_env: LuaEnv, *, on: bool) -> None:
    await lua_env.manager.target_configs.upsert(
        TargetConversationConfig(target_kind="agent", target_name="echo", multichannel=on)
    )


@pytest.mark.parametrize("multichannel", [True, False])
@pytest.mark.parametrize(
    ("answer", "masked"),
    [
        ("it is LINK-ABCD1234", f"it is {PAIR_CODE_MASK}"),
        ({"code": "LINK-ABCD1234", "size": 3}, {"code": PAIR_CODE_MASK, "size": 3}),
    ],
)
async def test_a_reply_carrying_a_pairing_code_is_recorded_masked_and_handed_over_as_given(
    answer, masked, multichannel, lua_env, interactions
):
    await _multichannel(lua_env, on=multichannel)
    await _ask(lua_env, interactions, _AskChannel("ok"))

    claim = await _claim(interactions, answer, external=isinstance(answer, dict))

    assert claim.outcome is AnswerClaimOutcome.ANSWERED
    record = await _the_record(lua_env)
    assert record.ask_reply is not None
    assert record.ask_reply.answer == (masked if multichannel else answer)
    state = await interactions.store.get_state(interactions.fake, _INTERACTION)
    assert state is not None
    assert state.response is not None
    assert state.response.answer == answer


@pytest.mark.parametrize(("sent_on", "replied_on"), [(False, True), (True, False)])
async def test_a_reply_is_masked_by_its_routes_target_as_it_stands_at_the_reply(
    sent_on, replied_on, lua_env, interactions
):
    await _multichannel(lua_env, on=sent_on)
    await _ask(lua_env, interactions, _AskChannel("ok"))
    await _multichannel(lua_env, on=replied_on)

    await _claim_over_the_channel(interactions, "LINK-ABCD1234")

    record = await _the_record(lua_env)
    assert record.ask_reply is not None
    assert record.ask_reply.answer == (PAIR_CODE_MASK if replied_on else "LINK-ABCD1234")


@pytest.mark.parametrize("multichannel", [True, False])
async def test_a_reply_whose_route_is_gone_is_masked_by_what_its_record_states(multichannel, lua_env, interactions):
    await _multichannel(lua_env, on=multichannel)
    await _ask(lua_env, interactions, _AskChannel("ok"))
    assert await lua_env.manager.delete_route("line")

    await _claim_over_the_channel(interactions, "LINK-ABCD1234")

    record = await _the_record(lua_env)
    assert record.ask_reply is not None
    assert record.ask_reply.answer == (PAIR_CODE_MASK if multichannel else "LINK-ABCD1234")
