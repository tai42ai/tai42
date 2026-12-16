"""Hooks-manager test doubles: one that records every emitted event, one whose emit always fails."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any


class RecordingHooksManager:
    """Records every ``on_event`` in ``events`` as a namespace of its ``topic`` and ``payload``."""

    def __init__(self) -> None:
        self.events: list[SimpleNamespace] = []

    async def on_event(self, topic: str, payload: Any, *, tool_kwargs_override: Any = None) -> None:
        self.events.append(SimpleNamespace(topic=topic, payload=payload))


class FailingHooksManager:
    """Records each ``on_event``'s topic in ``topics`` and raises, as an unreachable hooks backend does."""

    def __init__(self) -> None:
        self.topics: list[str] = []

    async def on_event(self, topic: str, payload: Any, *, tool_kwargs_override: Any = None) -> None:
        self.topics.append(topic)
        raise RuntimeError("the hooks backend is unreachable")
