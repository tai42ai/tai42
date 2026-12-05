"""A neutral channel the platform settles a delivery on, recording each settle it is handed."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelSettlement

from tai42_skeleton.channels import settle as settle_module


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
