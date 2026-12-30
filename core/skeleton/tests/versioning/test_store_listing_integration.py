"""The versioned store's population reads on real Postgres: active and every version, and the owned count.

There is no fake here. These need a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres. Selected without them, they fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_contract.versioning import ActiveVersion
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresVersionedStore, str]]:
    require_real_pg("the JOIN reads run as SQL")
    # The suite-wide autouse fixture points the store's ``client_ctx`` at the in-memory fake;
    # these reads need the real database, so the genuine seam is restored.
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_platform_chains()
    kind = f"listing_it_{uuid.uuid4().hex}"
    try:
        yield PostgresVersionedStore(), kind
    finally:
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = %s", (kind,))


async def _seed(store: PostgresVersionedStore, kind: str) -> None:
    await store.create(kind, "b", {"gen": 1})
    await store.save_version(kind, "b", {"gen": 2})
    await store.save_version(kind, "b", {"gen": 3})
    await store.rollback(kind, "b", 2)
    await store.create(kind, "a", {"gen": 1})
    await store.create(kind, "gone", {"gen": 1})
    await execute_store_sql(
        "UPDATE versioned_documents SET is_active = false WHERE kind = %s AND name = 'gone'", (kind,)
    )
    await store.create(f"{kind}_other", "a", {"gen": 9})


async def test_each_active_document_reads_its_active_version_and_body(real_store) -> None:
    store, kind = real_store
    try:
        await _seed(store, kind)
        ids = {record.name: record.id for record in await store.list(kind)}
        listed = await store.list_active_version_and_body(kind)
        assert listed == {
            "a": ActiveVersion(record_id=ids["a"], version=1, body={"gen": 1}),
            "b": ActiveVersion(record_id=ids["b"], version=2, body={"gen": 2}),
        }
        assert await store.get_active_version_and_body(kind, "b") == listed["b"]
    finally:
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = %s", (f"{kind}_other",))


async def test_the_documents_named_read_as_the_active_ones_of_their_kind(real_store) -> None:
    store, kind = real_store
    try:
        await _seed(store, kind)
        assert [record.name for record in await store.list(kind)] == ["a", "b"]
        named = await store.list_named(kind, ["b", "gone", "absent"])
        assert [(record.kind, record.name, record.active_version) for record in named] == [(kind, "b", 2)]
        assert await store.list_named(kind, []) == []
    finally:
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = %s", (f"{kind}_other",))


async def test_the_owned_count_reads_the_active_documents_of_the_owners_named(real_store) -> None:
    store, kind = real_store
    await store.create(kind, "a", {}, ownership={"owner": "p-1"})
    await store.save_version(kind, "a", {"gen": 2})
    await store.create(kind, "b", {}, ownership={"owner": "p-2"})
    await store.create(kind, "c", {}, ownership={"owner": "p-1"})
    await store.soft_delete(kind, "c")
    await store.create(kind, "unowned", {})
    assert await store.count_owned(kind, ["p-1"]) == 1
    assert await store.count_owned(kind, ["p-1", "p-2"]) == 2
    assert await store.count_owned(kind, ["p-3"]) == 0


async def test_every_version_of_each_active_document_reads_oldest_first(real_store) -> None:
    store, kind = real_store
    try:
        await _seed(store, kind)
        assert await store.list_every_version_body(kind) == {
            "a": [(1, {"gen": 1})],
            "b": [(1, {"gen": 1}), (2, {"gen": 2}), (3, {"gen": 3})],
        }
    finally:
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = %s", (f"{kind}_other",))
