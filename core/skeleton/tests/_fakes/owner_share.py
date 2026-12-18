"""A recorder of a stored file's owner-standing share against the act's key and held checks and fleet publishes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.ownership import OwnedKind
from tai42_contract.storage import ObjectStat, Storage
from tai42_contract.tools import ReferenceHolder

import tai42_skeleton.ownership.owner_write as owner_write_module
import tai42_skeleton.ownership.standing as standing_module
import tai42_skeleton.storage.stored_files as stored_files_module
from tai42_skeleton.template import ResourceManager

from .bus import FakeBus


def record_share_and_publish(monkeypatch: pytest.MonkeyPatch, bus: FakeBus) -> list[str]:
    """The act's events in order: ``share held`` and ``share released`` around each share, ``publish`` per publish.

    Every share is recorded once, at the block an owned write's standing is held in: the owned writes of named
    owners, or the owner's write of a named record under its lock.
    """
    events: list[str] = []
    real_owned_writes = standing_module.owned_writes
    real_record_locked = owner_write_module._record_locked
    real_publish = bus.publish

    @asynccontextmanager
    async def recorded() -> AsyncIterator[None]:
        events.append("share held")
        try:
            yield
        finally:
            events.append("share released")

    @asynccontextmanager
    async def recording_owned_writes(kind: OwnedKind, owners: Collection[str | None]) -> AsyncIterator[None]:
        async with real_owned_writes(kind, owners), recorded():
            yield

    @asynccontextmanager
    async def recording_record_locked(kind: OwnedKind, name: str) -> AsyncIterator[Any]:
        async with real_record_locked(kind, name) as share, recorded():
            yield share

    async def recording_publish(*args: Any, **kwargs: Any) -> Any:
        events.append("publish")
        return await real_publish(*args, **kwargs)

    monkeypatch.setattr(standing_module, "owned_writes", recording_owned_writes)
    monkeypatch.setattr(stored_files_module, "owned_writes", recording_owned_writes)
    monkeypatch.setattr(owner_write_module, "_record_locked", recording_record_locked)
    monkeypatch.setattr(bus, "publish", recording_publish)
    return events


def record_held_checks(monkeypatch: pytest.MonkeyPatch, manager: ResourceManager, events: list[str]) -> None:
    """Append ``holders`` to ``events`` at each of ``manager``'s held checks, a delete's read inside its standing."""
    store_writes = manager._store_writes
    real_held_templates = store_writes._held_templates

    async def recording_held_templates() -> dict[str, list[ReferenceHolder]]:
        events.append("holders")
        return await real_held_templates()

    monkeypatch.setattr(store_writes, "_held_templates", recording_held_templates)


def record_key_checks(monkeypatch: pytest.MonkeyPatch, provider: Storage, events: list[str]) -> None:
    """Append ``stat`` to ``events`` at each of ``provider``'s stats, the create's check of its key among them."""
    real_stat = provider.stat

    async def recording_stat(path: str) -> ObjectStat:
        events.append("stat")
        return await real_stat(path)

    monkeypatch.setattr(provider, "stat", recording_stat)
