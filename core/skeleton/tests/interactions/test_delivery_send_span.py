"""The ask channel-delivery send seam (tier 1 of the send-outcome layer): one
``send:<channel>`` span PER delivery ATTEMPT, so a retried delivery shows each attempt's
outcome (attempt 1 failed retryable, attempt 2 accepted) rather than one collapsed span.

Driven through an ASYNC park, which runs the full delivery retry loop and then returns a
``SuspendedInteraction`` immediately — exercising the seam without the blocking answer wait.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelDelivery, ChannelDeliveryError, ChannelNotification, SendOutcome
from tai42_contract.interactions import (
    SuspendedInteraction,
)
from tests._fakes.addressing_channels import AddressingChannel

from tai42_skeleton.interactions import ask
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.ask import delivery as delivery_module
from tai42_skeleton.interactions.ask.session_frames import DeliveryFrames
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore

from .._ask_delivery import delivery_frame, delivery_window
from .._deployment_settings import set_public_base_url
from .._fakes.recording_monitoring import RecordingMonitoring
from .._interactions_store import configure_interactions_store, pending_question_store


class _FlakyChannel(AddressingChannel):
    """Fails the first delivery attempt with a retryable error, accepts the second."""

    def __init__(self) -> None:
        self.attempts = 0

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.attempts += 1
        if self.attempts == 1:
            raise ChannelDeliveryError("transient 503", retryable=True)
        return self.outcome(delivery, [])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:  # pragma: no cover - unused here
        return self.outcome(notification, [])


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture(autouse=True)
def _store(monkeypatch, fake_redis, fake_client_ctx):
    return pending_question_store(monkeypatch, fake_redis, fake_client_ctx, "i-1")


async def test_one_span_per_delivery_attempt(
    monkeypatch, fake_client_ctx, parkable_tool_call, recording_monitoring, register_channel
):
    recording_monitoring.writer.active_trace_id = "trace-1"
    set_public_base_url(monkeypatch, "https://host.example")
    settings = InteractionsSettings(
        delivery_max_attempts=3,
        delivery_retry_backoff_seconds=0.01,
    )
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    channel = register_channel("flaky", _FlakyChannel())

    result = await ask(
        "proceed?",
        channel="flaky",
        recipient="+15550001111",
        mode="async",
        expiry_at=datetime.now(UTC) + timedelta(hours=1),
    )

    assert isinstance(result, SuspendedInteraction)
    assert channel.attempts == 2

    # One span per attempt: attempt 1 ERROR (retryable), attempt 2 accepted (no ERROR).
    assert [s["name"] for s in recording_monitoring.writer.spans] == ["send:flaky", "send:flaky"]
    assert [s["metadata"]["retry.attempt"] for s in recording_monitoring.writer.spans] == [1, 2]
    first_updates = recording_monitoring.writer.spans[0]["span"].updates
    assert first_updates[0]["level"].value == "ERROR"
    assert first_updates[0]["metadata"]["retryable"] is True
    # The accepted attempt's span carries no ERROR update.
    assert all(u["level"] is None for u in recording_monitoring.writer.spans[1]["span"].updates)
    # The recipient rides the input path on every attempt.
    assert recording_monitoring.writer.spans[0]["input"] == {"recipient": "+15550001111"}


class _RecordingChannel(AddressingChannel):
    """Accepts every delivery and keeps the frames it was handed."""

    def __init__(self) -> None:
        self.frames: list[ChannelDelivery] = []

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.frames.append(delivery)
        return self.outcome(delivery, [])

    async def notify(self, notification: ChannelNotification) -> SendOutcome:  # pragma: no cover - unused here
        return self.outcome(notification, [])


@pytest.mark.parametrize("sensitive", [True, False])
async def test_the_delivered_frame_carries_the_asks_sensitive(
    monkeypatch, fake_client_ctx, parkable_tool_call, register_channel, sensitive
):
    set_public_base_url(monkeypatch, "https://host.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    channel = register_channel("recording", _RecordingChannel())

    await ask(
        "your passphrase?",
        channel="recording",
        recipient="+15550001111",
        mode="async",
        expiry_at=datetime.now(UTC) + timedelta(hours=1),
        sensitive=sensitive,
    )

    assert [frame.sensitive for frame in channel.frames] == [sensitive]


# -- the delivery attempt span's retryable is the seam's decision ----------------------


class _AlwaysRetryableFailure(AddressingChannel):
    """Fails every delivery attempt with the same typed-retryable error."""

    def __init__(self) -> None:
        self.attempts = 0

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.attempts += 1
        raise ChannelDeliveryError("transient 503", retryable=True)

    async def notify(self, notification: ChannelNotification) -> SendOutcome:  # pragma: no cover - unused here
        return self.outcome(notification, [])


async def _deliver(
    monkeypatch: pytest.MonkeyPatch, channel_obj: Any, settings: InteractionsSettings, window: DeadlineWindow
) -> None:
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    await delivery_module.deliver_with_retry(
        channel_obj,
        DeliveryFrames(first=delivery_frame(window, question="proceed?"), fallback=None),
        InteractionStore("tai:interactions"),
        window,
        channel="synthetic",
        recipient="r-1",
        interaction_id="i-1",
        group="g-1",
        question="proceed?",
        sensitive=False,
    )


@pytest.fixture
def terminal_failures(monkeypatch) -> list[BaseException]:
    """Record the terminal failure instead of pruning a real store; the failure re-raises."""
    seen: list[BaseException] = []

    async def _report(store, exc, **kwargs) -> bool:
        seen.append(exc)
        return True

    monkeypatch.setattr(delivery_module, "_prune_and_report_failure", _report)
    return seen


def _retryable_flags(recording_monitoring: RecordingMonitoring) -> list[object]:
    return [s["span"].updates[0]["metadata"]["retryable"] for s in recording_monitoring.writer.spans]


async def test_the_last_delivery_attempt_says_not_retryable(monkeypatch, recording_monitoring, terminal_failures):
    recording_monitoring.writer.active_trace_id = "trace-1"
    settings = InteractionsSettings(delivery_max_attempts=2, delivery_retry_backoff_seconds=0.01)
    channel_obj = _AlwaysRetryableFailure()

    with pytest.raises(ChannelDeliveryError):
        await _deliver(monkeypatch, channel_obj, settings, delivery_window(30))

    assert channel_obj.attempts == 2
    assert _retryable_flags(recording_monitoring) == [True, False]
    assert len(terminal_failures) == 1


async def test_a_window_too_short_for_the_backoff_says_not_retryable_and_stops(
    monkeypatch, recording_monitoring, terminal_failures
):
    recording_monitoring.writer.active_trace_id = "trace-1"
    settings = InteractionsSettings(delivery_max_attempts=3, delivery_retry_backoff_seconds=60)
    channel_obj = _AlwaysRetryableFailure()

    with pytest.raises(ChannelDeliveryError):
        await _deliver(monkeypatch, channel_obj, settings, delivery_window(5))

    assert channel_obj.attempts == 1
    assert _retryable_flags(recording_monitoring) == [False]


async def test_the_retry_decision_is_made_once_per_failed_attempt_and_drives_the_backoff(
    monkeypatch, recording_monitoring, terminal_failures
):
    recording_monitoring.writer.active_trace_id = "trace-1"
    settings = InteractionsSettings(delivery_max_attempts=3, delivery_retry_backoff_seconds=0.01)
    calls: list[int] = []
    real_retry_delay = delivery_module.retry_delay

    def counting_retry_delay(exc, attempt, remaining, settings):
        calls.append(attempt)
        return real_retry_delay(exc, attempt, remaining, settings)

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def recording_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(delivery_module, "retry_delay", counting_retry_delay)
    monkeypatch.setattr(delivery_module.asyncio, "sleep", recording_sleep)

    with pytest.raises(ChannelDeliveryError):
        await _deliver(monkeypatch, _AlwaysRetryableFailure(), settings, delivery_window(30))

    assert calls == [1, 2, 3]
    assert sleeps == [0.01, 0.02]
    assert _retryable_flags(recording_monitoring) == [True, True, False]
