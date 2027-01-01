"""A version saved without moving the active pointer, on the store and on the in-memory store the suites use."""

from __future__ import annotations

import pytest
from tai42_contract.versioning import VersionedStore

from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._fakes.memory_versioned_store import MemoryVersionedStore


@pytest.fixture(params=[PostgresVersionedStore, MemoryVersionedStore])
async def saved(request: pytest.FixtureRequest, versioning_pg: object) -> VersionedStore:
    """A store holding the document ``page`` at version 1."""
    store: VersionedStore = request.param()
    await store.create("page", "home", {"n": 1})
    return store


async def _current(store: VersionedStore) -> dict[int, bool]:
    return {version.version: version.is_current for version in await store.list_versions("page", "home")}


async def test_a_version_saved_without_moving_the_pointer_is_appended_and_not_current(saved: VersionedStore):
    version = await saved.save_version("page", "home", {"n": 2}, make_active=False)

    assert (version.version, version.is_current) == (2, False)
    assert (await saved.get("page", "home")).active_version == 1
    assert await saved.get_active_body("page", "home") == {"n": 1}
    assert (await saved.get_version("page", "home", 2)).body == {"n": 2}


async def test_the_next_version_saved_moves_the_pointer_past_it(saved: VersionedStore):
    await saved.save_version("page", "home", {"n": 2}, make_active=False)
    version = await saved.save_version("page", "home", {"n": 3})

    assert (version.version, version.is_current) == (3, True)
    assert await _current(saved) == {1: False, 2: False, 3: True}


async def test_a_version_saved_without_moving_the_pointer_is_made_active_by_a_rollback(saved: VersionedStore):
    await saved.save_version("page", "home", {"n": 2}, make_active=False)
    await saved.rollback("page", "home", 2)

    assert await _current(saved) == {1: False, 2: True}
