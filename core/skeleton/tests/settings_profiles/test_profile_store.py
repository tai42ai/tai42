"""The concrete ``SettingsProfileStoreView`` over an in-memory generic store.

Pins the view's two jobs: delegation to ``kind="settings_profile"`` and the
generic→profile error mapping. The generic store's own Postgres semantics are
covered in ``tests/versioning``; here the store is a faithful in-memory stand-in
so the view logic is exercised in isolation.
"""

from __future__ import annotations

import pytest
from tai42_contract.settings_profiles import SettingsProfileBody
from tai42_contract.settings_profiles.errors import (
    SettingsProfileExistsError,
    SettingsProfileNotFoundError,
    SettingsProfileVersionNotFoundError,
)

from tai42_skeleton.settings_profiles.store import SettingsProfileStoreView

from .._fakes.memory_versioned_store import MemoryVersionedStore


def _body(*, description: str = "d", env=None, secret_keys=None) -> SettingsProfileBody:
    return SettingsProfileBody(
        description=description, env=env or {"API_KEY": "s"}, secret_keys=secret_keys or ["API_KEY"]
    )


@pytest.fixture
def store() -> MemoryVersionedStore:
    return MemoryVersionedStore()


@pytest.fixture
def view(store: MemoryVersionedStore) -> SettingsProfileStoreView:
    return SettingsProfileStoreView(store)


# -- delegation + body round-trip -------------------------------------------


async def test_create_persists_full_body(view, store):
    await view.create_profile("p", _body(env={"A": "1"}, secret_keys=["A"]))
    assert ("settings_profile", "p") in store.docs
    body = await view.get_active_body("p")
    assert body.description == "d"
    assert body.env == {"A": "1"}
    assert body.secret_keys == ["A"]


async def test_save_version_appends_full_body(view):
    await view.create_profile("p", _body(env={"A": "1"}))
    await view.save_version("p", SettingsProfileBody(description="v2", env={"B": "2"}, secret_keys=[]))
    # A profile version is a whole-body replace — no per-field carry-forward.
    body = await view.get_active_body("p")
    assert body.description == "v2"
    assert body.env == {"B": "2"}
    assert body.secret_keys == []
    assert (await view.get_version("p", 1)).body["env"] == {"A": "1"}


async def test_list_profiles_delegates(view):
    await view.create_profile("a", _body())
    await view.create_profile("b", _body())
    assert sorted(r.name for r in await view.list_profiles()) == ["a", "b"]


async def test_list_versions_marks_current(view):
    await view.create_profile("p", _body())
    await view.save_version("p", _body(description="v2"))
    versions = await view.list_versions("p")
    assert [(v.version, v.is_current) for v in versions] == [(1, False), (2, True)]


async def test_rollback_delegates(view):
    await view.create_profile("p", _body(env={"A": "1"}))
    await view.save_version("p", _body(env={"A": "2"}))
    rec = await view.rollback("p", 1)
    assert rec.active_version == 1
    assert (await view.get_active_body("p")).env == {"A": "1"}


async def test_soft_delete_delegates(view, store):
    await view.create_profile("p", _body())
    await view.soft_delete("p")
    assert ("settings_profile", "p") not in store.docs


# -- error mapping ----------------------------------------------------------


async def test_duplicate_maps_to_profile_exists(view):
    await view.create_profile("p", _body())
    with pytest.raises(SettingsProfileExistsError):
        await view.create_profile("p", _body())


async def test_missing_maps_to_profile_not_found(view):
    with pytest.raises(SettingsProfileNotFoundError):
        await view.get_profile("nope")
    with pytest.raises(SettingsProfileNotFoundError):
        await view.get_active_body("nope")
    with pytest.raises(SettingsProfileNotFoundError):
        await view.list_versions("nope")
    with pytest.raises(SettingsProfileNotFoundError):
        await view.save_version("nope", _body())
    with pytest.raises(SettingsProfileNotFoundError):
        await view.soft_delete("nope")


async def test_missing_version_maps_to_profile_version_not_found(view):
    await view.create_profile("p", _body())
    with pytest.raises(SettingsProfileVersionNotFoundError):
        await view.get_version("p", 99)
    with pytest.raises(SettingsProfileVersionNotFoundError):
        await view.rollback("p", 99)
