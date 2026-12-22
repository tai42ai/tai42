"""A REAL Postgres round-trip of the versioned-document backup section: seed documents +
version history across TWO kinds (one with a rollback-independent append log, one
soft-deleted so its history survives as a ghost), export the two tables, wipe, then import
and assert the store reads every row back — the two-table ``document_id`` foreign key, the
opaque JSON bodies, the tag arrays, and the ``is_active`` soft-delete flag all intact.

The SQL round-trip is pinned without a live store in ``test_backup.py``; only a real
database exercises the FK link, the json bodies, and the ``ON CONFLICT (id) DO UPDATE`` upserts. It is
Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, it fails."""

from __future__ import annotations

import copy
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_kit.clients import client_ctx
from tai42_kit.db import apply_migrations
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql, fetch_store_value

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.db import skeleton_entry
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from .._refused_text import each_refused_text
from .._written_order import DOCUMENT, FORM, written

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresVersionedStore, str, str]]:
    require_real_pg("the two-table FK + json")
    # The suite-wide autouse fixture points the store's ``client_ctx`` at the in-memory fake;
    # seeding needs the REAL durable store, so restore the genuine pooled seam.
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    token = uuid.uuid4().hex[:12]
    kind1, kind2 = f"vk1-{token}", f"vk2-{token}"
    await _wipe(kind1, kind2)
    yield PostgresVersionedStore(), kind1, kind2
    await _wipe(kind1, kind2)


async def _wipe(kind1: str, kind2: str) -> None:
    # The FK cascade drops the version rows with their parent document.
    await execute_store_sql("DELETE FROM versioned_documents WHERE kind IN (%s, %s)", (kind1, kind2))


def _scope(payload: dict[str, Any], kind1: str, kind2: str) -> dict[str, Any]:
    """Narrow the export to this run's two kinds — a shared database holds other kinds the
    round-trip must not touch — carrying the version rows whose document belongs to them."""
    documents = [d for d in payload["documents"] if d["kind"] in (kind1, kind2)]
    doc_ids = {d["id"] for d in documents}
    versions = [v for v in payload["versions"] if v["document_id"] in doc_ids]
    return {"documents": documents, "versions": versions}


async def test_backup_round_trip_preserves_history_and_soft_delete(
    real_store: tuple[PostgresVersionedStore, str, str],
) -> None:
    store, kind1, kind2 = real_store
    # kind1/"a": an append log of two versions (active pointer at v2).
    await store.create(kind1, "a", {"n": 1}, ["first"])
    await store.save_version(kind1, "a", {"n": 2}, ["second"])
    # kind2/"b": created then soft-deleted — its history must survive as an inactive ghost.
    await store.create(kind2, "b", {"m": "x"})
    await store.soft_delete(kind2, "b")

    payload = _scope(await export_versioned_documents(), kind1, kind2)
    assert len(payload["documents"]) == 2
    assert len(payload["versions"]) == 3  # a@v1, a@v2, b@v1

    await _wipe(kind1, kind2)
    created = await import_versioned_documents(payload)
    assert created.errors == []
    assert created.created == 2  # two documents restored
    assert created.updated == 0

    # The append log restored intact: active pointer at v2, both bodies + tags present.
    version, body = await store.get_active_version_and_body(kind1, "a")
    assert (version, body) == (2, {"n": 2})
    versions = {v.version: (v.body, v.tags) for v in await store.list_versions(kind1, "a")}
    assert versions == {1: ({"n": 1}, ["first"]), 2: ({"n": 2}, ["second"])}

    # The soft-deleted ghost survived: absent from the active listing, present in the table
    # with ``is_active = false`` and its one version row.
    assert [r.name for r in await store.list(kind2)] == []
    assert await _row_is_active(kind2, "b") is False
    assert await _version_count(kind2, "b") == 1

    # A second import of the same payload is idempotent — every document already present.
    again = await import_versioned_documents(payload)
    assert again.created == 0
    assert again.details["skipped_existing"] == 2


async def test_a_body_reads_back_as_written_from_the_store_and_through_the_backup(
    real_store: tuple[PostgresVersionedStore, str, str],
) -> None:
    store, kind1, kind2 = real_store
    await store.create(kind1, "a", DOCUMENT)
    await store.save_version(kind1, "a", FORM)

    async def bodies() -> dict[int, str]:
        return {v.version: written(v.body) for v in await store.list_versions(kind1, "a")}

    as_written = {1: written(DOCUMENT), 2: written(FORM)}
    assert await bodies() == as_written
    _version, active = await store.get_active_version_and_body(kind1, "a")
    assert written(active) == written(FORM)

    payload = _scope(await export_versioned_documents(), kind1, kind2)
    assert {v["version"]: written(v["body"]) for v in payload["versions"]} == as_written
    await _wipe(kind1, kind2)
    await import_versioned_documents(payload)
    assert await bodies() == as_written


@each_refused_text
async def test_a_body_whose_text_is_refused_stores_nothing(
    real_store: tuple[PostgresVersionedStore, str, str], text: str, refusal: type[Exception]
) -> None:
    store, kind1, kind2 = real_store
    await store.create(kind1, "a", DOCUMENT)

    async def read() -> list[Any]:
        payload = _scope(await export_versioned_documents(), kind1, kind2)
        return [await store.list(kind1), await store.list(kind2), await store.list_versions(kind1, "a"), payload]

    before = await read()
    for body in ({"note": text}, {text: "note"}):
        with pytest.raises(refusal):
            await store.create(kind2, "b", body)
        with pytest.raises(refusal):
            await store.save_version(kind1, "a", body)
        changed = copy.deepcopy(before[-1])
        changed["documents"][0]["name"] = "renamed"
        changed["versions"][0]["body"] = body
        with pytest.raises(refusal):
            await import_versioned_documents(changed, mode="overwrite")
    assert await read() == before


async def _row_is_active(kind: str, name: str) -> bool:
    value = await fetch_store_value(
        "SELECT is_active FROM versioned_documents WHERE kind = %s AND name = %s", (kind, name)
    )
    assert value is not None
    return bool(value)


async def _version_count(kind: str, name: str) -> int:
    value = await fetch_store_value(
        "SELECT count(*) FROM versioned_document_versions v "
        "JOIN versioned_documents d ON d.id = v.document_id "
        "WHERE d.kind = %s AND d.name = %s",
        (kind, name),
    )
    assert isinstance(value, int)
    return value
