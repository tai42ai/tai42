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
from tai42_contract.states.ownership import StateTemplateOwnership
from tai42_contract.storage import StoragePathConflictError
from tai42_contract.template import TemplateEviction
from tai42_contract.tools import ReferenceHolder
from tai42_kit.time_testing import park_until
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import bound_view
from tai42_kit.utils.data.jq_library_testing import provider_bound
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app import instance
from tai42_skeleton.app.template_delete_referees import agent_holders_of
from tai42_skeleton.jq_library import StoredJqLibrary
from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.storage.ownership import stored_ids_starting_with
from tai42_skeleton.template import ResourceManager

from ..states.fake_service_store import FakeStatesStore
from ..template._manager_fixtures import _InMemoryStorage
from .bus import FakeBus
from .jq_library_rows import LibraryRows, copy_of, install_library_rows
from .live_principals import every_owner_live
from .served_references import no_media_of_this_deployment, unread_served_media
from .stored_use import EveryStoredIdUsable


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


def _stored_copy(text: str) -> str:
    """The copy a write of ``text`` stores; ``text`` as it is where no write stores it."""
    try:
        return copy_of(text)
    except JqLibraryError:
        return text


class LibraryPlace:
    """The installed place: its store, bus, states store and service, and the holders a test names."""

    def __init__(self, store: ShapedStorage, bus: FakeBus, states_store: FakeStatesStore, rows: LibraryRows) -> None:
        self.store = store
        self.bus = bus
        self.states_store = states_store
        self.rows = rows
        self.states = StatesService(store=states_store)  # type: ignore[arg-type]
        self.holders: dict[str, list[ReferenceHolder]] = {}

    async def held_templates(self) -> dict[str, list[ReferenceHolder]]:
        return {stored_id: found for stored_id, found in self.holders.items() if found}

    def published(self) -> list[dict[str, Any]]:
        return [call[0] for call in self.bus.publish_calls]

    def store_file(self, key: str, text: str, owner: str = DEPLOYMENT_PRINCIPAL, **fields: object) -> None:
        """Store the uploaded file ``key`` as ``owner``'s, typed as ``text``, with the copy its write stores."""
        self.store.items[f"jq-library/files/{key}"] = _stored_copy(text)
        self.rows.own(key, text, owner, **fields)

    async def store_template_file(self, name: str, text: str, **ownership: object) -> None:
        """Store a state template ``name`` of an empty fragment, its jq file typed as ``text``."""
        self.store.items[f"jq-library/state-templates/{name}.jq"] = _stored_copy(text)
        await self.states_store.upsert_template(
            name,
            {"name": name, "schema": {"type": "object"}},
            None,
            programs={},
            jq_source=text,
            ownership=StateTemplateOwnership.model_validate({"owner": DEPLOYMENT_PRINCIPAL, **ownership}),
        )

    @property
    def library(self) -> StoredJqLibrary:
        """The app's library."""
        return instance.app._jq_library

    def evict(self) -> None:
        """Drop the library held, as a write of the files does."""
        self.library.evicted(TemplateEviction(path=LIBRARY_DIR_ID, prefix=True))

    async def held_defs(self) -> set[str]:
        """The name of every def the app's library holds, in whosever view it is."""
        return set((await self.library.current()).by_name)

    async def run(self, program: str, owner: str = DEPLOYMENT_PRINCIPAL) -> Any:
        """What ``program`` gives of ``null``, composed in ``owner``'s view."""
        async with bound_view(owner):
            return await run_jq_first(program, None)


@contextmanager
def install_library_place(
    monkeypatch: pytest.MonkeyPatch, items: dict[str, str], *, bus: FakeBus | None = None
) -> Iterator[LibraryPlace]:
    """Install a place holding ``items`` on the app, with the states service; every principal's account is live.

    A ``.jq`` item is an uploaded library file of the deployment's, typed as given. ``bus`` is the app's bus, a serving
    member's when not given.
    """
    every_owner_live(monkeypatch)
    store = ShapedStorage({key: _stored_copy(text) if key.endswith(".jq") else text for key, text in items.items()})
    rows = install_library_rows(monkeypatch)
    rows.own_stored(items)
    place = LibraryPlace(store, bus or FakeBus(remotes=["serve-w1"]), FakeStatesStore(), rows)
    manager = ResourceManager(
        store,
        on_evicted=instance.app._fire_template_evicted,
        held_templates=place.held_templates,
        held_alone=agent_holders_of,
        stored_uses=EveryStoredIdUsable,
        deployment_media_id=no_media_of_this_deployment,
        load_served_media=unread_served_media,
        stored_ids_starting_with=stored_ids_starting_with,
    )
    monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", manager)
    monkeypatch.setattr(instance.app, "_bus", place.bus)
    monkeypatch.setattr(instance.app._serving_core, "_states_service", place.states)
    monkeypatch.setattr(tai42_app, "_impl", instance.app)
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    with provider_bound(instance.app._jq_library):
        yield place


__all__ = ["LibraryPlace", "ShapedStorage", "holder", "install_library_place"]
