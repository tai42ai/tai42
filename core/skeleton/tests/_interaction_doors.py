"""The interactions doors that read the store's settings or open its client, and a test's wiring of the two.

The router package re-exports each door under its module's own name, so the modules are imported by path.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

import pytest

from tai42_skeleton.interactions.settings import InteractionsSettings

answer_module = import_module("tai42_skeleton.routers.interactions.answer")
callback_module = import_module("tai42_skeleton.routers.interactions.callback")
callback_react_module = import_module("tai42_skeleton.routers.interactions.callback_react")
stream_module = import_module("tai42_skeleton.routers.interactions.stream")


def wire_door_client(monkeypatch: pytest.MonkeyPatch, client_ctx: Any) -> None:
    """Open every connection of the callback and the stream doors through ``client_ctx``."""
    for module in (callback_module, stream_module):
        monkeypatch.setattr(module, "client_ctx", client_ctx)


def wire_door_settings(monkeypatch: pytest.MonkeyPatch, settings: InteractionsSettings) -> None:
    """Have the answer, the callback, the reaction and the stream doors read ``settings``."""
    for module in (answer_module, callback_module, callback_react_module, stream_module):
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)
