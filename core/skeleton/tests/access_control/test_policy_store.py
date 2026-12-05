"""The ``AcPolicyStore`` view over an in-memory generic store.

Pins the view's one piece of logic — create-or-append — in isolation: the FIRST
write for a ``user_id`` inserts version 1 (``create``), a later changed write
appends (``save_version``), an unchanged write is a no-op, and rollback/history
delegate straight through. The generic store's own Postgres semantics are covered
in ``tests/versioning``; here the store is a faithful in-memory stand-in.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.versioning.errors import (
    DocumentNotFoundError,
    DocumentVersionNotFoundError,
)

from tai42_skeleton.access_control.policy_store import AcPolicyStore

from .._fakes.memory_versioned_store import MemoryVersionedStore


def _policy(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"scopes": ["s"], "policy_data": {}, "condition": None}
    base.update(over)
    return base


@pytest.fixture
def store() -> MemoryVersionedStore:
    return MemoryVersionedStore()


@pytest.fixture
def view(store: MemoryVersionedStore) -> AcPolicyStore:
    return AcPolicyStore(store)


async def test_first_write_creates_version_one(view: AcPolicyStore, store: MemoryVersionedStore) -> None:
    # A uniform ``save_version`` would raise DocumentNotFoundError here; the view's
    # create-or-append inserts version 1 instead.
    wrote = await view.write("u1", _policy(condition="a"))
    assert wrote is True
    assert store.docs[("ac_policy", "u1")]["active"] == 1
    assert (await view.get_active_body("u1"))["condition"] == "a"


async def test_second_changed_write_appends(view: AcPolicyStore) -> None:
    await view.write("u1", _policy(condition="a"))
    wrote = await view.write("u1", _policy(condition="b"))
    assert wrote is True
    versions = await view.list_versions("u1")
    assert [v.version for v in versions] == [1, 2]
    assert [v.is_current for v in versions] == [False, True]
    assert (await view.get_active_body("u1"))["condition"] == "b"


async def test_unchanged_write_is_noop(view: AcPolicyStore) -> None:
    await view.write("u1", _policy(condition="a"))
    wrote = await view.write("u1", _policy(condition="a"))
    assert wrote is False
    assert [v.version for v in await view.list_versions("u1")] == [1]


async def test_rollback_repoints_active(view: AcPolicyStore) -> None:
    await view.write("u1", _policy(condition="a"))
    await view.write("u1", _policy(condition="b"))
    rec = await view.rollback("u1", 1)
    assert rec.active_version == 1
    assert (await view.get_active_body("u1"))["condition"] == "a"


async def test_missing_version_raises(view: AcPolicyStore) -> None:
    await view.write("u1", _policy())
    with pytest.raises(DocumentVersionNotFoundError):
        await view.get_version("u1", 99)


async def test_history_absent_raises_not_found(view: AcPolicyStore) -> None:
    with pytest.raises(DocumentNotFoundError):
        await view.list_versions("ghost")
