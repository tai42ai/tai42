"""Hooks-manager test doubles: recording every emitted event, failing each, or holding the first."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from tai42_kit.time_testing import park_until

from tai42_skeleton.conversations.manual_inbound import MANUAL_INBOUND_EVENT_TOPIC
from tai42_skeleton.hooks.runs.models import OwnedRecordName


class RecordingHooksManager:
    """Records every ``on_event`` in ``events`` as a namespace of its ``topic``, ``payload`` and ``about``."""

    def __init__(self) -> None:
        self.events: list[SimpleNamespace] = []

    async def on_event(
        self,
        topic: str,
        payload: Any,
        *,
        tool_kwargs_override: Any = None,
        about: OwnedRecordName | None = None,
    ) -> None:
        self.events.append(SimpleNamespace(topic=topic, payload=payload, about=about))


class ManualInboundHooks(RecordingHooksManager):
    """Records every event; :meth:`manual` reads the manual-mode inbounds among them."""

    def manual(self) -> list[dict[str, Any]]:
        """Each manual-inbound payload, as the hook store's JSON holds it."""
        return [json.loads(json.dumps(e.payload)) for e in self.events if e.topic == MANUAL_INBOUND_EVENT_TOPIC]


class HoldingHooksManager(ManualInboundHooks):
    """Records each event and holds the first manual-mode inbound's emit until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def on_event(
        self,
        topic: str,
        payload: Any,
        *,
        tool_kwargs_override: Any = None,
        about: OwnedRecordName | None = None,
    ) -> None:
        await super().on_event(topic, payload, tool_kwargs_override=tool_kwargs_override, about=about)
        if topic == MANUAL_INBOUND_EVENT_TOPIC and len(self.manual()) == 1:
            await park_until(self.release)


class FailingHooksManager:
    """Records each ``on_event``'s topic in ``topics`` and raises, as an unreachable hooks backend does."""

    def __init__(self) -> None:
        self.topics: list[str] = []

    async def on_event(
        self,
        topic: str,
        payload: Any,
        *,
        tool_kwargs_override: Any = None,
        about: OwnedRecordName | None = None,
    ) -> None:
        self.topics.append(topic)
        raise RuntimeError("the hooks backend is unreachable")
