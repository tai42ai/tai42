"""The jq library's place installed on the app the doors read, for the tests of its writers.

A REAL :class:`ResourceManager` over an in-memory provider with one id space for files and directories, the real
states service over an in-memory store behind the app's states facet, a :class:`FakeBus` as the app's bus, and the
app's own held library bound as the current one. :func:`install_library_place` installs it for one test.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.storage import StoragePathConflictError
from tai42_contract.tools import ReferenceHolder
from tai42_kit.time_testing import park_until
from tai42_kit.utils.data.jq_library import JqLibraryProvider, bind_library_provider, current_library

from tai42_skeleton.app import instance
from tai42_skeleton.jq_library.referees import JqLibraryRefereeRegistry
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.template import ResourceManager

from ..states.fake_service_store import FakeStatesStore
from ..template._manager_fixtures import _InMemoryStorage
from .bus import FakeBus
from .stored_use import EveryStoredIdUsable
from .template_holders import app_held_through_store, app_write_referee


class ShapedStorage(_InMemoryStorage):
    """The in-memory store with one id space for files and directories, as every backend keeps it.

    ``upload_gate``, when set, is awaited by every upload before it stores, so a test can hold writers mid-write.
    """

    upload_gate: asyncio.Event | None = None

    async def upload(self, path: str, content: str) -> None:
        if self.upload_gate is not None:
            await park_until(self.upload_gate)
        under = [key for key in self.items if key.startswith(f"{path}/")]
        if under:
            raise StoragePathConflictError(path, under)
        parts = path.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in self.items:
                raise StoragePathConflictError(path, [ancestor])
        await super().upload(path, content)


def holder(name: str) -> ReferenceHolder:
    """A stored object naming a file, as a referee answers it."""
    return ReferenceHolder(kind="preset version", tag="presets", name=name, summary=f"preset {name!r} names it")


class LibraryPlace:
    """The installed place: its store, bus, states store and service, and the holders a test names."""

    def __init__(self, store: ShapedStorage, bus: FakeBus, states_store: FakeStatesStore) -> None:
        self.store = store
        self.bus = bus
        self.states_store = states_store
        self.states = StatesService(store=states_store)  # type: ignore[arg-type]
        self.holders: dict[str, list[ReferenceHolder]] = {}

    async def held_templates(self) -> dict[str, list[ReferenceHolder]]:
        return {stored_id: found for stored_id, found in self.holders.items() if found}

    def published(self) -> list[dict[str, Any]]:
        return [call[0] for call in self.bus.publish_calls]

    async def held_defs(self) -> set[str]:
        return set((await current_library()).by_name)


@contextmanager
def install_library_place(
    monkeypatch: pytest.MonkeyPatch, items: dict[str, str], *, bus: FakeBus | None = None
) -> Iterator[LibraryPlace]:
    """Install a place holding ``items`` on the app, with the states service and its referee registered.

    ``bus`` is the app's bus, a serving member's when not given.
    """
    store = ShapedStorage(dict(items))
    place = LibraryPlace(store, bus or FakeBus(remotes=["serve-w1"]), FakeStatesStore())
    manager = ResourceManager(
        store,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=place.held_templates,
        held_through_store=app_held_through_store,
        write_referee=app_write_referee,
        stored_uses=EveryStoredIdUsable,
    )
    monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", manager)
    monkeypatch.setattr(instance.app, "_bus", place.bus)
    monkeypatch.setattr(instance.app._serving_core, "_states_service", place.states)
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    referees = JqLibraryRefereeRegistry()
    referees.register(place.states.jq_library_referee)
    monkeypatch.setattr(instance.app._serving_core, "_jq_library_referee_registry", referees)
    replaced: JqLibraryProvider = bind_library_provider(instance.app._jq_library)
    try:
        yield place
    finally:
        bind_library_provider(replaced)


__all__ = ["LibraryPlace", "ShapedStorage", "holder", "install_library_place"]
