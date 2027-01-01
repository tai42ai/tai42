"""A REAL Postgres round-trip of the versioned-document backup section: seed documents +
version history across TWO kinds (one with a rollback-independent append log, one
soft-deleted so its history survives as a ghost), export the two tables, wipe, then import
and assert the store reads every row back — the two-table ``document_id`` foreign key, the
opaque JSON bodies, the tag arrays, and the ``is_active`` soft-delete flag all intact.

The SQL round-trip is pinned without a live store in ``test_backup.py``; only a real
database exercises the FK link, the json bodies, the ids it gives, its unique indexes and the
snapshot the export reads. Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres. Selected without them, it fails."""

from __future__ import annotations

import copy
import uuid
from collections.abc import AsyncIterator
from importlib import import_module
from typing import Any, Literal

import pytest
from psycopg import AsyncCursor
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql, fetch_store_value

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.access_control import policy_version
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._refused_text import each_refused_text
from .._written_order import DOCUMENT, FORM, written

import_module("tai42_skeleton.access_control.policy_store")  # registers the access policies' kind
import_module(
    "tai42_skeleton.access_control.role_apply"
)  # registers the role kind's reader and its bind after a restore

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresVersionedStore, str, str]]:
    require_real_pg("the two-table FK + json")
    # The suite-wide autouse fixture points the store's ``client_ctx`` at the in-memory fake;
    # seeding needs the REAL durable store, so restore the genuine pooled seam.
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_platform_chains()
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
    restored = await store.get_active_version_and_body(kind1, "a")
    assert (restored.version, restored.body) == (2, {"n": 2})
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
    active = await store.get_active_version_and_body(kind1, "a")
    assert written(active.body) == written(FORM)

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


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_restore_over_records_added_and_remade_since_the_backup_matches_them_by_name(
    real_store: tuple[PostgresVersionedStore, str, str], mode: Literal["skip", "overwrite"]
) -> None:
    store, kind1, kind2 = real_store
    await store.create(kind1, "remade", {"n": 1})
    # One name with a deleted and a live record.
    await store.create(kind1, "both", {"n": "gone"})
    await store.soft_delete(kind1, "both")
    await store.create(kind1, "both", {"n": "live"})
    payload = _scope(await export_versioned_documents(), kind1, kind2)
    await _wipe(kind1, kind2)
    await store.create(kind1, "remade", {"n": "again"})
    await store.create(kind2, "added", {"n": "new"})

    first = await import_versioned_documents(payload, mode)

    assert (first.created, first.errors) == (2, [])
    assert await store.get_active_body(kind2, "added") == {"n": "new"}
    assert await store.get_active_body(kind1, "both") == {"n": "live"}
    remade = {v.version: v.body for v in await store.list_versions(kind1, "remade")}
    assert remade == ({1: {"n": "again"}} if mode == "skip" else {1: {"n": "again"}, 2: {"n": 1}})
    assert await _version_count(kind1, "both") == 2

    stored = _scope(await export_versioned_documents(), kind1, kind2)
    again = await import_versioned_documents(payload, mode)
    assert (again.created, again.errors) == (0, [])
    assert _scope(await export_versioned_documents(), kind1, kind2) == stored

    # The ids are the database's own, so a new record takes the next one.
    await store.create(kind2, "later", {"n": 3})


async def test_an_overwriting_restore_over_a_record_that_moved_on_moves_its_mark_back_and_adds_no_row(
    real_store: tuple[PostgresVersionedStore, str, str],
) -> None:
    store, kind1, kind2 = real_store
    await store.create(kind1, "a", {"n": 1})
    payload = _scope(await export_versioned_documents(), kind1, kind2)
    await store.save_version(kind1, "a", {"n": 2})

    for _restore in range(2):
        await import_versioned_documents(payload, "overwrite")
        active = await store.get_active_version_and_body(kind1, "a")
        assert (active.version, active.body) == (1, {"n": 1})
        assert [v.version for v in await store.list_versions(kind1, "a")] == [1, 2]


async def test_an_archive_of_a_rolled_back_record_restores_over_its_earlier_versions(
    real_store: tuple[PostgresVersionedStore, str, str],
) -> None:
    store, kind1, kind2 = real_store
    await store.create(kind1, "a", {"n": 1})
    await store.save_version(kind1, "a", {"n": 2})
    await store.save_version(kind1, "a", {"n": 3})
    await store.rollback(kind1, "a", 2)
    payload = _scope(await export_versioned_documents(), kind1, kind2)
    await _wipe(kind1, kind2)
    await store.create(kind1, "a", {"n": 1})

    for _restore in range(2):
        await import_versioned_documents(payload, "overwrite")
        active = await store.get_active_version_and_body(kind1, "a")
        assert (active.version, active.body) == (2, {"n": 2})
        assert {v.version: v.body for v in await store.list_versions(kind1, "a")} == {
            1: {"n": 1},
            2: {"n": 2},
            3: {"n": 3},
        }


async def test_an_overwriting_restore_adds_nothing_to_a_standing_policy_history(
    real_store: tuple[PostgresVersionedStore, str, str], policy_history: str
) -> None:
    store, _kind1, _kind2 = real_store
    await store.create("ac_policy", policy_history, {"n": 1})
    exported = await export_versioned_documents()
    documents = [d for d in exported["documents"] if (d["kind"], d["name"]) == ("ac_policy", policy_history)]
    payload = {
        "documents": documents,
        "versions": [v for v in exported["versions"] if v["document_id"] == documents[0]["id"]],
    }
    await store.save_version("ac_policy", policy_history, {"n": 2})

    report = await import_versioned_documents(payload, "overwrite")

    assert (report.updated, report.details["skipped_existing"], report.errors) == (0, 1, [])
    active = await store.get_active_version_and_body("ac_policy", policy_history)
    assert (active.version, active.body) == (2, {"n": 2})
    assert [v.version for v in await store.list_versions("ac_policy", policy_history)] == [1, 2]


@pytest.fixture
async def policy_history(real_store: tuple[PostgresVersionedStore, str, str]) -> AsyncIterator[str]:
    name = f"p-{uuid.uuid4().hex[:12]}"
    yield name
    await execute_store_sql("DELETE FROM versioned_documents WHERE kind = 'ac_policy' AND name = %s", (name,))


async def test_a_role_narrowed_by_a_restore_moves_the_policy_version_once_the_role_is_committed(
    real_store: tuple[PostgresVersionedStore, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _kind1, _kind2 = real_store
    name = f"r-{uuid.uuid4().hex[:12]}"
    narrow = {"name": name, "description": "", "base_tier": "viewer", "scopes": ["read"], "grants": {}}
    read_at_bump: list[Any] = []

    async def bump() -> None:
        read_at_bump.append((await store.get_active_body("role", name))["scopes"])

    monkeypatch.setattr(policy_version, "bump_policy_version", bump)
    try:
        await store.create("role", name, narrow)
        exported = await export_versioned_documents()
        documents = [d for d in exported["documents"] if (d["kind"], d["name"]) == ("role", name)]
        versions = [v for v in exported["versions"] if v["document_id"] == documents[0]["id"]]
        await store.save_version("role", name, narrow | {"scopes": ["*"]})

        report = await import_versioned_documents({"documents": documents, "versions": versions}, "overwrite")

        assert report.errors == []
        assert read_at_bump == [["read"]]
    finally:
        await execute_store_sql("DELETE FROM versioned_documents WHERE kind = 'role' AND name = %s", (name,))


async def test_a_document_created_between_the_export_s_two_reads_is_in_neither(
    real_store: tuple[PostgresVersionedStore, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, kind1, kind2 = real_store
    await store.create(kind1, "a", {"n": 1})
    execute = AsyncCursor.execute
    created: list[str] = []

    async def creating_after_the_documents(cursor: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        answered = await execute(cursor, query, *args, **kwargs)
        if not created and str(query).startswith("SELECT id, kind, name, active_version"):
            created.append("b")
            await store.create(kind2, "b", {"n": 2})
        return answered

    monkeypatch.setattr(AsyncCursor, "execute", creating_after_the_documents)
    payload = await export_versioned_documents()

    assert created == ["b"]
    exported = {d["id"] for d in payload["documents"]}
    assert not [d for d in payload["documents"] if d["kind"] == kind2]
    assert {v["document_id"] for v in payload["versions"]} <= exported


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
