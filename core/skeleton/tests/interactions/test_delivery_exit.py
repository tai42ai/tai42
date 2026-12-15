"""The delivery's exit: every end of ``deliver_with_retry`` reports the delivery over, then completes what is owed.

An end that commits while the delivery runs owes its settle; the door that ended it finds the delivery
still running and leaves it; the delivery's exit marks itself over and completes it, after its last
send. Every attempt after the delivery's first that finds the question ended sends nothing more. A
raise that delivers nothing after the persist reports the delivery over and clears what is owed
without calling the channel.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.channels import (
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelSettlement,
    SendOutcome,
)
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import poll_until, wait_reached

from tai42_skeleton.interactions.ask import delivery as delivery_module
from tai42_skeleton.interactions.ask.delivery import deliver_with_retry
from tai42_skeleton.interactions.ask.prepared import PreparedAsk
from tai42_skeleton.interactions.ask.session_frames import DeliveryFrames
from tai42_skeleton.interactions.ask.timing import DeadlineWindow

from .._ask_delivery import delivery_frame, delivery_window
from .._fakes.addressing_channels import AddressingChannel
from .._fakes.settling_channel import record_settles, settle_deadline
from .._interactions_store import configure_interactions_store
from ._continuation_support import make_wired as _make_wired

_IID = "d-1"


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    return _make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def ledger(monkeypatch) -> list[Any]:
    return record_settles(monkeypatch)  # type: ignore[return-value]


@pytest.fixture
def quick_retry(monkeypatch):
    monkeypatch.setenv("INTERACTIONS_DELIVERY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("INTERACTIONS_DELIVERY_RETRY_BACKOFF_SECONDS", "0.05")
    reset_all_settings()
    yield
    reset_all_settings()


class _ScriptedChannel(AddressingChannel):
    """A neutral channel whose sends run ``script`` in turn and append ``("deliver", id)`` to ``ledger``."""

    def __init__(self, ledger: list[Any], script: list[Any]) -> None:
        self._ledger = ledger
        self._script = list(script)

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        step = self._script.pop(0) if self._script else None
        if isinstance(step, BaseException):
            raise step
        if step is not None:
            await step()
        self._ledger.append(("deliver", delivery.interaction_id))
        return self.outcome(delivery, ["m-1"])

    async def notify(self, notification: Any) -> SendOutcome:  # pragma: no cover - not reached
        raise NotImplementedError


async def _persisted(wired, window: DeadlineWindow) -> None:
    request = InteractionRequest(
        interaction_id=_IID,
        group_id="dg",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key(_IID),
        created_at=window.created_at,
        timeout_at=window.timeout_at,
        channel="neutral",
        recipient="r1",
    )
    await wired.store.add(wired.fake, request, idle_ttl=600)


async def _answer(wired) -> None:
    response = InteractionResponse(interaction_id=_IID, answer="yes", answered_by="t", answered_at=datetime.now(UTC))
    assert await wired.store.record_answer(wired.fake, response, "dg", reply_ttl=60) is True


def _frame(window: DeadlineWindow) -> ChannelDelivery:
    return delivery_frame(window, interaction_id=_IID, recipient="r1")


async def _deliver(wired, channel: _ScriptedChannel, window: DeadlineWindow, *, fallback: bool = False) -> None:
    await deliver_with_retry(
        channel,
        DeliveryFrames(first=_frame(window), fallback=_frame(window) if fallback else None),
        wired.store,
        window,
        channel="neutral",
        recipient="r1",
        interaction_id=_IID,
        group="dg",
        question="?",
        sensitive=False,
    )


def _settled(window: DeadlineWindow, end: str) -> tuple[str, ChannelSettlement]:
    settlement = ChannelSettlement(
        interaction_id=_IID,
        recipient="r1",
        timeout_at=settle_deadline(window.timeout_at),
        end=end,  # type: ignore[arg-type]
    )
    return ("neutral", settlement)


async def test_an_answer_during_the_backoff_stops_the_delivery_and_its_exit_settles_once(wired, ledger, quick_retry):
    window = delivery_window(60)
    await _persisted(wired, window)

    async def _fail_then_answer() -> None:
        await _answer(wired)
        raise ChannelDeliveryError("transient", retryable=True)

    channel = _ScriptedChannel(ledger, [_fail_then_answer])
    await _deliver(wired, channel, window)

    # No second send for an ended question; the exit completed the answer's owed settle.
    assert ledger == [_settled(window, "answered")]
    assert await wired.store.read_settle_due(wired.fake, _IID) is None
    assert await wired.store.delivery_over(wired.fake, _IID)


async def test_an_answer_during_a_refused_form_stops_the_fallback_and_its_exit_settles_once(wired, ledger):
    window = delivery_window(60)
    await _persisted(wired, window)

    async def _answer_then_refuse() -> None:
        await _answer(wired)
        raise ChannelInputError("no form key")

    channel = _ScriptedChannel(ledger, [_answer_then_refuse])
    await _deliver(wired, channel, window, fallback=True)

    # The fallback's first attempt reads the status: no link is sent for an answered question.
    assert ledger == [_settled(window, "answered")]
    assert await wired.store.read_settle_due(wired.fake, _IID) is None
    assert await wired.store.delivery_over(wired.fake, _IID)


async def test_a_refused_form_of_a_pending_question_sends_the_fallback(wired, ledger):
    window = delivery_window(60)
    await _persisted(wired, window)

    channel = _ScriptedChannel(ledger, [ChannelInputError("no form key")])
    await _deliver(wired, channel, window, fallback=True)

    assert ledger == [("deliver", _IID)]
    assert await wired.store.delivery_over(wired.fake, _IID)


async def test_an_answer_while_the_send_is_in_flight_is_settled_after_the_send(wired, ledger):
    window = delivery_window(60)
    await _persisted(wired, window)
    sent = asyncio.Event()

    async def _answered_in_flight() -> None:
        await _answer(wired)
        sent.set()

    channel = _ScriptedChannel(ledger, [_answered_in_flight])
    await _deliver(wired, channel, window)

    assert sent.is_set()
    assert ledger == [("deliver", _IID), _settled(window, "answered")]
    assert await wired.store.read_settle_due(wired.fake, _IID) is None


async def test_a_delivery_that_returns_marks_itself_over_and_settles_nothing(wired, ledger):
    window = delivery_window(60)
    await _persisted(wired, window)

    await _deliver(wired, _ScriptedChannel(ledger, []), window)

    assert ledger == [("deliver", _IID)]
    assert await wired.store.delivery_over(wired.fake, _IID)


async def test_a_terminal_failure_prunes_and_its_exit_settles_the_withdrawal(wired, ledger, monkeypatch):
    async def _no_event(**kwargs: Any) -> None:
        return None

    monkeypatch.setattr(delivery_module, "emit_delivery_failed", _no_event)
    window = delivery_window(60)
    await _persisted(wired, window)
    channel = _ScriptedChannel(ledger, [ChannelDeliveryError("refused", retryable=False)])

    with pytest.raises(ChannelDeliveryError, match="refused"):
        await _deliver(wired, channel, window)

    assert ledger == [_settled(window, "withdrawn")]
    assert await wired.store.read_settle_due(wired.fake, _IID) is None


async def test_a_cancellation_mid_send_prunes_and_its_exit_settles_the_withdrawal(wired, ledger):
    window = delivery_window(60)
    await _persisted(wired, window)
    in_send = asyncio.Event()

    async def _hangs() -> None:
        in_send.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(_deliver(wired, _ScriptedChannel(ledger, [_hangs]), window))
    await wait_reached(in_send, "the send")
    task.cancel()
    await poll_until(task.done)

    assert task.cancelled()
    assert ledger == [_settled(window, "withdrawn")]
    assert await wired.store.read_settle_due(wired.fake, _IID) is None
    assert await wired.store.delivery_over(wired.fake, _IID)


async def test_an_ask_left_undelivered_reports_its_delivery_over_and_clears_what_it_owes_uncalled(wired, ledger):
    window = delivery_window(60)
    await _persisted(wired, window)
    response = InteractionResponse(interaction_id=_IID, answer=None, answered_by="t", answered_at=datetime.now(UTC))
    assert await wired.store.record_withdrawal(wired.fake, response, "dg", cause="stopped") is True
    assert await wired.store.read_settle_due(wired.fake, _IID) is not None
    prepared = PreparedAsk(
        interaction_id=_IID,
        group="dg",
        question="?",
        fmt=AnswerFormat.TEXT,
        options=None,
        format_payload=None,
        stored_media=None,
        payload=None,
        on_mismatch=None,  # type: ignore[arg-type]
        sensitive=False,
        channel="neutral",
        recipient="r1",
        sender_identity=None,
        channel_obj=None,
        window=window,
        callback=None,
        store=wired.store,
        reply_key=wired.store.reply_key(_IID),
    )

    await prepared.leave_undelivered()

    assert ledger == []
    assert await wired.store.read_settle_due(wired.fake, _IID) is None
    assert await wired.store.delivery_over(wired.fake, _IID)
