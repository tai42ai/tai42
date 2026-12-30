"""The jq library's stored files a removal deletes, and the fleet locks it takes, recorded."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from tai42_skeleton.app import instance


class RemovedLibraryFiles:
    """The stored files deleted, in order, and how often a fleet lock was taken."""

    has_provider = True

    def __init__(self) -> None:
        self.removed: list[str] = []
        self.locks = 0

    async def remove_objects_unasked(self, paths: list[str]) -> None:
        self.removed.extend(paths)

    @asynccontextmanager
    async def exclusive(self, _name: str) -> AsyncIterator[None]:
        self.locks += 1
        yield

    @classmethod
    def install(cls, monkeypatch: pytest.MonkeyPatch, removal: object) -> RemovedLibraryFiles:
        """Serve the removal module's storage and the app's bus from a fresh recorder."""
        recorder = cls()
        app = SimpleNamespace(storage=SimpleNamespace(resource_manager=recorder))
        monkeypatch.setattr(removal, "tai42_app", app)
        monkeypatch.setattr(instance, "app", SimpleNamespace(bus=recorder))
        return recorder
