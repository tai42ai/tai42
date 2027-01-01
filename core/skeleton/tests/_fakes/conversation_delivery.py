"""Doubles for what the delivery modules read, each set on the modules that bind the name it stands for."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import pytest

from tai42_skeleton.conversations import (
    cache,
    delivery,
    delivery_api,
    delivery_channel,
    delivery_sweep,
    delivery_tasks,
    sends,
)


def serve_delivery_manager(monkeypatch: pytest.MonkeyPatch, manager: Callable[[], object]) -> None:
    """Have ``manager`` answer the conversations manager where the executor, the callback delivery, the tasks and
    the sweep name it. The channel delivery reads it through the cache module, which this leaves as it is."""
    for module in (delivery, delivery_api, delivery_tasks, delivery_sweep):
        monkeypatch.setattr(module, "get_conversations_manager", manager)


def serve_manager_to_turns_and_deliveries(monkeypatch: pytest.MonkeyPatch, manager: object) -> None:
    """Have ``manager`` answer the conversations manager to the turn, the channel delivery and the stores a test
    builds, which read it through the cache module, and to the delivery modules that bind its name."""
    monkeypatch.setattr(cache, "get_conversations_manager", lambda: manager)
    serve_delivery_manager(monkeypatch, lambda: manager)


def serve_delivery_app(monkeypatch: pytest.MonkeyPatch, app: object) -> None:
    """Have ``app`` answer the channels a delivery sends through."""
    for module in (delivery, delivery_channel):
        monkeypatch.setattr(module, "tai42_app", app)


def spawn_deliveries_by(monkeypatch: pytest.MonkeyPatch, spawn: Callable[[Coroutine[Any, Any, None]], object]) -> None:
    """Have ``spawn`` take every background task a delivery or a send starts."""
    for module in (delivery, delivery_channel, sends):
        monkeypatch.setattr(module, "_spawn", spawn)


def confirm_deliveries_by(monkeypatch: pytest.MonkeyPatch, confirm: Callable[[str, float], Awaitable[None]]) -> None:
    """Have ``confirm`` stand for the grace confirmation a delivery or a send schedules."""
    for module in (delivery, delivery_channel, sends):
        monkeypatch.setattr(module, "_confirm_after_grace", confirm)
