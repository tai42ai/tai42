"""The ask dispatcher never hands a channel a delivery whose deadline has passed.

``deliver_with_retry`` is the only caller of ``Channel.deliver``; a neutral recording channel
proves the refusal for a past sync deadline, a past async expiry, and a deadline that passes during
the retry backoff.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelDelivery, ChannelDeliveryError, SendOutcome
from tai42_kit.settings import reset_all_settings
from tests._ask_delivery import delivery_frame, delivery_window
from tests._fakes.addressing_channels import AddressingChannel
from tests._interactions_store import pending_question_store

from tai42_skeleton.interactions.ask import delivery as delivery_module
from tai42_skeleton.interactions.ask.delivery import deliver_with_retry
from tai42_skeleton.interactions.ask.session_frames import DeliveryFrames
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.interactions.store import InteractionStore


class _RecordingChannel(AddressingChannel):
    """A neutral channel that records each delivery and fails each one with ``failures`` in turn."""

    def __init__(self, failures: list[BaseException] | None = None) -> None:
        self.delivered: list[ChannelDelivery] = []
        self._failures = list(failures or [])

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.delivered.append(delivery)
        if self._failures:
            raise self._failures.pop(0)
        return self.outcome(delivery, [])

    async def notify(self, notification: Any) -> SendOutcome:  # pragma: no cover - not reached
        return self.outcome(notification, [])


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx) -> InteractionStore:
    return pending_question_store(monkeypatch, fake_redis, fake_client_ctx, "i-1")


@pytest.fixture
def pruned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def _prune(store: Any, interaction_id: str, group_id: str) -> str:
        calls.append(interaction_id)
        return "pruned"

    async def _emit(**kwargs: Any) -> None:
        calls.append(f"event:{kwargs['interaction_id']}")

    monkeypatch.setattr(delivery_module, "prune", _prune)
    monkeypatch.setattr(delivery_module, "emit_delivery_failed", _emit)
    return calls


def _window_due(timeout_at: datetime) -> DeadlineWindow:
    """A window with the budget left on the loop's clock whose stored deadline is ``timeout_at``."""
    return replace(delivery_window(30), timeout_at=timeout_at)


async def _deliver(channel: _RecordingChannel, window: DeadlineWindow) -> None:
    await deliver_with_retry(
        channel,
        DeliveryFrames(first=delivery_frame(window), fallback=None),
        InteractionStore("tai:interactions"),
        window,
        channel="probe",
        recipient=None,
        interaction_id="i-1",
        group="g-1",
        question="?",
        sensitive=False,
    )


@pytest.mark.parametrize("past", [timedelta(seconds=1), timedelta(hours=2)])
async def test_a_delivery_past_its_deadline_is_never_sent_and_the_question_is_pruned(pruned, past):
    # A sync frame whose timeout passed, or an async park whose expiry passed: same refusal.
    channel = _RecordingChannel()
    with pytest.raises(ChannelDeliveryError, match="already timed out") as caught:
        await _deliver(channel, _window_due(datetime.now(UTC) - past))
    assert channel.delivered == []
    assert caught.value.retryable is False
    assert "nothing was sent" in str(caught.value)
    assert pruned == ["i-1", "event:i-1"]


async def test_a_deadline_passing_during_the_backoff_is_refused_before_the_next_send(pruned, monkeypatch):
    # The dispatcher reads the interactions settings at each use: three attempts, a short backoff apart.
    monkeypatch.setenv("INTERACTIONS_DELIVERY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("INTERACTIONS_DELIVERY_RETRY_BACKOFF_SECONDS", "0.05")
    reset_all_settings()
    channel = _RecordingChannel(failures=[ChannelDeliveryError("transient", retryable=True)])
    start = datetime.now(UTC)

    class _Clock(datetime):
        """The dispatcher's wall clock: before the deadline until the first send, past it after."""

        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return start + timedelta(seconds=2 if channel.delivered else 0)

    monkeypatch.setattr(delivery_module, "datetime", _Clock)
    window = _window_due(start + timedelta(seconds=1))
    with pytest.raises(ChannelDeliveryError, match="already timed out"):
        await _deliver(channel, window)
    assert len(channel.delivered) == 1
    assert pruned == ["i-1", "event:i-1"]


async def test_a_live_delivery_is_sent(pruned):
    channel = _RecordingChannel()
    await _deliver(channel, _window_due(datetime.now(UTC) + timedelta(minutes=5)))
    assert len(channel.delivered) == 1
    assert pruned == []
