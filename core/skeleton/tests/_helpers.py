"""Shared cross-suite test helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import (
    ChannelAddress,
    ChannelDelivery,
    ChannelDeliveryError,
    ChannelNotification,
    ChannelSettlement,
    SendOutcome,
)
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import bus_settings as bus_settings_module
from tai42_skeleton.channels import settle as settle_module
from tai42_skeleton.config.deployment_env import capture_deployment_env, reset_deployment_env
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.settings.public_base_url import public_base_url_settings


def set_public_base_url(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """Set (or unset) ``TAI_PUBLIC_BASE_URL`` and drop its cached settings so the next read sees it."""
    if value is None:
        monkeypatch.delenv("TAI_PUBLIC_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("TAI_PUBLIC_BASE_URL", value)
    public_base_url_settings.cache_clear()


def recapture_deployment_env() -> None:
    """Capture the current ``os.environ`` as the deployment env, replacing the test's own first capture.

    A test that models a name the deployment sets sets it, then calls this.
    """
    reset_deployment_env()
    capture_deployment_env()


@contextmanager
def another_skeleton_major(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """Run the block as a skeleton of a major other than the running one, and yield that major.

    Bus settings built inside the block are the settings of a worker of that major, so one
    process can hold workers of two majors on one Redis.
    """
    other = bus_settings_module.skeleton_major() + 1
    with monkeypatch.context() as patch:
        patch.setattr(bus_settings_module, "skeleton_major", lambda: other)
        yield other


def inline_templated_text(text: TemplatedText) -> str:
    """The inline body of ``text``, for a renderer fake that resolves nothing stored.

    A stored-``id`` templated text carries ``content is None``, and such a fake cannot
    read that resource; the empty string is the render of a present-but-empty INLINE
    body, so the stored shape fails here instead of passing for an empty render.
    ``AssertionError`` sits outside the render-failure types the condition doors convert
    into a refusal, so it surfaces as a test failure rather than a plausible deny.
    """
    if text.content is None:
        raise AssertionError(f"this renderer fake resolves no stored resource: {text!r}")
    return text.content


class AddressingChannel:
    """Base for channel fakes: the ``Channel`` protocol's address side.

    ``resolve_address`` answers the send's own recipient and identity, or the fake's defaults
    when the send names none, and :meth:`outcome` reports a completed send from the same
    address with the provider ids the fake assigned it.
    """

    default_identity = "+15550001111"
    default_recipient = "+15550002222"

    def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        return ChannelAddress(
            our_identity=sender_identity or self.default_identity, address=recipient or self.default_recipient
        )

    def outcome(self, send: ChannelNotification | ChannelDelivery, message_ids: list[str]) -> SendOutcome:
        address = self.resolve_address(send.recipient, getattr(send, "sender_identity", None))
        return SendOutcome(our_identity=address.our_identity, address=address.address, message_ids=message_ids)


class DeliverOnlyChannel(AddressingChannel):
    """Base for delivery-focused channel fakes: satisfies the full ``Channel``
    protocol by declaring it cannot notify — ``notify`` raises
    ``NotImplementedError``, exactly as the contract prescribes for a channel
    without a notify capability. Subclasses implement ``deliver``."""

    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        raise NotImplementedError


class _SettlingChannel:
    """A neutral channel that records each settle it is handed, under the channel name it was resolved by.

    While ``faults`` holds a count above zero, a settle is recorded and then raises a retryable
    ``ChannelDeliveryError``, one count spent per raise.
    """

    def __init__(self, name: str, ledger: list[tuple[str, ChannelSettlement]], faults: list[int]) -> None:
        self._name = name
        self._ledger = ledger
        self._faults = faults

    async def settle(self, settlement: ChannelSettlement) -> None:
        self._ledger.append((self._name, settlement))
        if self._faults[0] > 0:
            self._faults[0] -= 1
            raise ChannelDeliveryError("settle store unreachable", retryable=True)


def settle_deadline(timeout_at: datetime) -> datetime:
    """The deadline a settle hands the channel for a question due at ``timeout_at``, kept by the store to the ms."""
    return datetime.fromtimestamp(int(timeout_at.timestamp() * 1000) / 1000, UTC)


def record_settles(monkeypatch: pytest.MonkeyPatch, *, faults: int = 0) -> list[tuple[str, ChannelSettlement]]:
    """Resolve every channel the platform settles a delivery on to a neutral settling channel; its ledger.

    Each entry is the channel's name and the settlement it was handed, in order, a raised attempt
    included. The first ``faults`` settles raise a retryable ``ChannelDeliveryError`` after they are
    recorded.
    """
    ledger: list[tuple[str, ChannelSettlement]] = []
    remaining = [faults]
    monkeypatch.setattr(settle_module, "resolve_channel", lambda name: _SettlingChannel(name, ledger, remaining))
    return ledger


def pending_question_store(monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx, interaction_id: str):
    """The store a delivery reads its question's status from and reports its exit to: the fake, the question pending.

    The delivery's own connections open on ``fake_redis``; returns the store whose state key holds the pending status.
    """
    from tai42_skeleton.interactions import helper as helper_module
    from tai42_skeleton.interactions.store import InteractionStore

    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    store = InteractionStore("tai:interactions")
    fake_redis._hset(store.state_key(interaction_id), mapping={"status": "pending"})
    return store


async def await_add_event(fake_redis, store, timeout: float = 2.0) -> tuple[str, str]:
    """Poll the events stream until an ``interaction.add`` event appears and
    return its ``(interaction_id, group_id)``; fail the test on timeout."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        for _entry_id, fields in await fake_redis.xrange(store.events_key):
            if fields.get("type") == "interaction.add":
                return fields["interaction_id"], fields["group_id"]
        await asyncio.sleep(0.01)
    raise AssertionError("no interaction.add event was written")


def delivery_window(seconds: float) -> DeadlineWindow:
    """An ask's time window of ``seconds`` from now, on the running loop's clock."""
    now = datetime.now(UTC)
    return DeadlineWindow(
        budget=seconds,
        created_at=now,
        timeout_at=now + timedelta(seconds=seconds),
        deadline=asyncio.get_running_loop().time() + seconds,
    )


def delivery_frame(
    window: DeadlineWindow, *, interaction_id: str = "i-1", recipient: str | None = None, question: str = "?"
) -> ChannelDelivery:
    """A text question's delivery frame due at ``window``'s deadline."""
    return ChannelDelivery(
        interaction_id=interaction_id,
        recipient=recipient,
        question=question,
        answer_format="text",
        sensitive=False,
        callback_url="https://h.example/api/interactions/callback/tk",
        timeout_at=window.timeout_at,
    )
