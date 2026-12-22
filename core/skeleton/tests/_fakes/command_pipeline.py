"""A non-transactional redis pipeline over an async client: each queued command runs on ``execute``, in order.

Each command runs on its own on the target, so a write another client makes between two of them lands
between them, as the server may interleave a non-transactional pipeline with other clients' commands.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class CommandPipeline:
    """Queues each command called on it and, on ``execute``, awaits it on ``target`` in order."""

    def __init__(self, target: Any) -> None:
        self._target = target
        self._queued: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, command: str) -> Callable[..., CommandPipeline]:
        def queue(*args: Any, **kwargs: Any) -> CommandPipeline:
            self._queued.append((command, args, kwargs))
            return self

        return queue

    async def execute(self) -> list[Any]:
        queued, self._queued = self._queued, []
        return [await getattr(self._target, command)(*args, **kwargs) for command, args, kwargs in queued]
