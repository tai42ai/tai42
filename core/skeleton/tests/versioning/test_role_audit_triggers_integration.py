"""REAL-Postgres tests for the ``kind='role_audit'`` append-only triggers.

The role-edit audit trail rides the generic versioned store under
``kind='role_audit'``. The skeleton baseline migration installs three row
triggers that make those documents append-only IN THE DATABASE, so no code path or
bug can rewrite the security record. These tests prove the triggers on real
Postgres — there is no fake for DB-side triggers, so they need a live server.

Proven here:

* an APPEND (create → save_version) succeeds — a new version row plus the
  ``active_version`` pointer bump are the only legitimate audit writes and must NOT
  be blocked;
* a direct ``UPDATE`` of a role_audit version row RAISES (versions are immutable);
* a hard ``DELETE`` of the role_audit document RAISES (no erasing the trail);
* a soft-delete ``is_active`` flip RAISES;
* a ``rename`` RAISES;
* an overwriting restore over a standing audit trail leaves it as it stands;
* a NON-role_audit kind is entirely unaffected — normal edit / rename / soft-delete
  / hard-delete still work.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from importlib import import_module

import psycopg
import pytest
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql, fetch_store_value

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents
from tai42_skeleton.versioning.store import PostgresVersionedStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains

import_module("tai42_skeleton.access_control.role_audit")  # registers the role audit's kind

pytestmark = pytest.mark.integration

_AUDIT_KIND = "role_audit"


async def _cleanup(tag: str) -> None:
    """Remove every row this test tagged. role_audit rows are undeletable while the
    triggers are live, so disable USER triggers on both tables for the delete (the FK
    cascade is a system trigger and stays on), then re-enable. Disabling triggers is
    the owner-level admin escape the WORM boundary deliberately leaves open."""
    like = f"%{tag}%"
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute("ALTER TABLE versioned_document_versions DISABLE TRIGGER USER")
        await conn.execute("ALTER TABLE versioned_documents DISABLE TRIGGER USER")
        await conn.execute("DELETE FROM versioned_documents WHERE name LIKE %s", (like,))
        await conn.execute("ALTER TABLE versioned_documents ENABLE TRIGGER USER")
        await conn.execute("ALTER TABLE versioned_document_versions ENABLE TRIGGER USER")


@pytest.fixture
async def real_store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[PostgresVersionedStore, str]]:
    require_real_pg("the DB-side triggers")
    # The suite-wide autouse fixture points the store's ``client_ctx`` at the in-memory
    # versioning fake so the offline suite never opens Postgres; this test needs the REAL
    # thing (the fake cannot exhibit the DB-side append-only audit triggers), so restore the
    # genuine seam.
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    # Rebuild cached settings so ``TAI_DATABASE_DEFAULT_PG_*`` from the environment is read.
    reset_all_settings()
    # Apply the skeleton chain through the real runner so the test exercises the EXACT
    # role_audit triggers that ship — never a hand-copied duplicate that could drift.
    await apply_platform_chains()
    tag = uuid.uuid4().hex
    try:
        yield PostgresVersionedStore(), tag
    finally:
        await _cleanup(tag)


async def _audit_doc_id(kind: str, name: str) -> int:
    doc_id = await fetch_store_value(
        "SELECT id FROM versioned_documents WHERE kind = %s AND name = %s AND is_active",
        (kind, name),
    )
    assert isinstance(doc_id, int)
    return doc_id


async def test_role_audit_append_succeeds(real_store) -> None:
    """create + save_version: a new version row and the active_version bump — the
    legitimate audit append — are NOT blocked by the guards."""
    store, tag = real_store
    name = f"role_{tag}"

    await store.create(_AUDIT_KIND, name, {"event": 1})
    version = await store.save_version(_AUDIT_KIND, name, {"event": 2})

    assert version.version == 2
    versions = await store.list_versions(_AUDIT_KIND, name)
    assert [v.version for v in versions] == [1, 2]
    assert versions[-1].is_current  # active_version bumped to 2


async def test_role_audit_version_update_raises(real_store) -> None:
    """A direct UPDATE of a role_audit version row RAISES — versions are immutable."""
    store, tag = real_store
    name = f"role_{tag}"
    await store.create(_AUDIT_KIND, name, {"event": 1})
    doc_id = await _audit_doc_id(_AUDIT_KIND, name)

    with pytest.raises(psycopg.errors.RaiseException):
        await execute_store_sql(
            "UPDATE versioned_document_versions SET body = %s WHERE document_id = %s AND version = 1",
            ('{"event": "tampered"}', doc_id),
        )
    # The original body is untouched.
    body = await store.get_active_body(_AUDIT_KIND, name)
    assert body == {"event": 1}


async def test_role_audit_version_delete_raises(real_store) -> None:
    """A direct DELETE of a role_audit version row RAISES — history is append-only."""
    store, tag = real_store
    name = f"role_{tag}"
    await store.create(_AUDIT_KIND, name, {"event": 1})
    doc_id = await _audit_doc_id(_AUDIT_KIND, name)

    with pytest.raises(psycopg.errors.RaiseException):
        await execute_store_sql(
            "DELETE FROM versioned_document_versions WHERE document_id = %s AND version = 1",
            (doc_id,),
        )


async def test_role_audit_doc_delete_raises(real_store) -> None:
    """A hard delete of the role_audit document RAISES — no erasing the trail (and the
    FK cascade never reaches the version rows)."""
    store, tag = real_store
    name = f"role_{tag}"
    await store.create(_AUDIT_KIND, name, {"event": 1})

    with pytest.raises(psycopg.errors.RaiseException):
        await store.delete(_AUDIT_KIND, name)
    # Still present.
    assert await store.get_active_body(_AUDIT_KIND, name) == {"event": 1}


async def test_role_audit_is_active_flip_raises(real_store) -> None:
    """A soft-delete is_active flip on a role_audit document RAISES."""
    store, tag = real_store
    name = f"role_{tag}"
    await store.create(_AUDIT_KIND, name, {"event": 1})

    with pytest.raises(psycopg.errors.RaiseException):
        await store.soft_delete(_AUDIT_KIND, name)


async def test_role_audit_rename_raises(real_store) -> None:
    """A rename of a role_audit document RAISES."""
    store, tag = real_store
    name = f"role_{tag}"
    await store.create(_AUDIT_KIND, name, {"event": 1})

    with pytest.raises(psycopg.errors.RaiseException):
        await store.rename(_AUDIT_KIND, name, f"renamed_{tag}")


async def test_an_overwriting_restore_over_an_edited_role_leaves_its_audit_as_it_stands(real_store) -> None:
    """A restore of an archive holding an audit trail that stands changes no row of it, so no guard refuses it."""
    store, tag = real_store
    name = f"role_{tag}"
    await store.create(_AUDIT_KIND, name, {"event": 1})
    exported = await export_versioned_documents()
    documents = [d for d in exported["documents"] if (d["kind"], d["name"]) == (_AUDIT_KIND, name)]
    payload = {
        "documents": documents,
        "versions": [v for v in exported["versions"] if v["document_id"] == documents[0]["id"]],
    }
    await store.save_version(_AUDIT_KIND, name, {"event": 2})

    report = await import_versioned_documents(payload, "overwrite")

    assert (report.updated, report.details["skipped_existing"], report.errors) == (0, 1, [])
    assert [(v.version, v.body) for v in await store.list_versions(_AUDIT_KIND, name)] == [
        (1, {"event": 1}),
        (2, {"event": 2}),
    ]
    assert await store.get_active_body(_AUDIT_KIND, name) == {"event": 2}


async def test_non_role_audit_kind_unaffected(real_store) -> None:
    """A kind that is NOT role_audit keeps the store's full mutable surface: edit,
    version-tag update, rename, soft-delete, and hard-delete all still work."""
    store, tag = real_store
    kind = f"kind_{tag}"
    name = f"doc_{tag}"

    await store.create(kind, name, {"v": 1})
    await store.save_version(kind, name, {"v": 2})
    # A version-row UPDATE (tags) is allowed for a non-audit kind.
    await store.set_version_tags(kind, name, 1, ["reviewed"])
    v1 = await store.get_version(kind, name, 1)
    assert v1.tags == ["reviewed"]
    # Rename is allowed.
    renamed = f"doc2_{tag}"
    await store.rename(kind, name, renamed)
    # Soft-delete (is_active flip) is allowed.
    await store.soft_delete(kind, renamed)
    # Recreate + hard-delete (with FK cascade of version rows) is allowed.
    await store.create(kind, renamed, {"v": 1})
    await store.delete(kind, renamed)
