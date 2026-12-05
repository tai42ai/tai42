"""Store-level versioned-document backup: the two-table SQL round-trip.

Postgres is faked at the kit ``client_ctx`` seam (a stateful in-memory model of
the ``versioned_documents`` + ``versioned_document_versions`` tables) so the
export/import SQL is exercised with no real database. The section is registered
``secret=True`` and is kind-agnostic — ONE section carries EVERY kind — which the
round-trip pins by populating rows across two kinds.
"""

from __future__ import annotations

from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.backup.sections import register_core_sections
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents

from ._backup_pg import (
    ROW_CREATED_AT,
    FakeVersioningBackupPg,
    seed_versioned_documents,
)

_PRESET_OWNERSHIP = {"owner": "alice", "visibility": "shared", "shared_with": ["bob"], "enabled": False}


async def test_backup_round_trip_restores_documents_and_history(pg: FakeVersioningBackupPg):
    seed_versioned_documents(pg)
    original_docs = sorted((dict(d) for d in pg.documents), key=lambda d: d["id"])
    original_versions = sorted((dict(v) for v in pg.versions), key=lambda v: v["id"])

    payload = await export_versioned_documents()

    # Wipe both tables, then import the payload.
    pg.documents.clear()
    pg.versions.clear()
    report = await import_versioned_documents(payload)

    # Every document (across BOTH kinds + the soft-deleted ghost) restored with its
    # active_version pointer and is_active flag intact.
    restored_docs = sorted((dict(d) for d in pg.documents), key=lambda d: d["id"])
    assert restored_docs == original_docs
    # Every version row restored under its original document_id (the FK link).
    restored_versions = sorted((dict(v) for v in pg.versions), key=lambda v: v["id"])
    assert restored_versions == original_versions

    # Wipe → import is all-new.
    assert report.created == 3
    assert report.updated == 0
    assert report.errors == []


async def test_backup_reimport_over_existing_is_idempotent(pg: FakeVersioningBackupPg):
    seed_versioned_documents(pg)
    payload = await export_versioned_documents()

    # Re-import over the already-present rows under overwrite: same ids, so every
    # document upserts as "updated" and the tables are unchanged.
    report = await import_versioned_documents(payload, "overwrite")

    assert report.created == 0
    assert report.updated == 3
    assert len(pg.documents) == 3
    assert len(pg.versions) == 6


async def test_backup_reimport_under_skip_leaves_existing(pg: FakeVersioningBackupPg):
    seed_versioned_documents(pg)
    payload = await export_versioned_documents()

    # Re-import over the already-present rows under skip (the default): each existing
    # document id is a clean skip, none is re-upserted, and the tables are unchanged.
    report = await import_versioned_documents(payload)

    assert report.created == 0
    assert report.updated == 0
    assert report.details["skipped_existing"] == 3
    assert len(pg.documents) == 3
    assert len(pg.versions) == 6


async def test_backup_round_trip_preserves_a_preset_secret_reference(pg: FakeVersioningBackupPg):
    # A preset body whose ``fixed_kwargs`` carries a ``!ENV ${VAR}`` secret reference:
    # the store keeps the marker verbatim, so the body-opaque backup carries it through
    # export → import unchanged (the store never held a resolved credential to leak).
    marker = "!ENV ${BACKUP_PRESET_SECRET}"
    pg.documents.append(
        {
            "id": 1,
            "kind": "preset",
            "name": "ref",
            "active_version": 1,
            "is_active": True,
            "created_at": ROW_CREATED_AT,
            "ownership": _PRESET_OWNERSHIP,
        }
    )
    pg.versions.append(
        {
            "id": 1,
            "document_id": 1,
            "version": 1,
            "body": {"base_tool": "echo", "description": "Echo.", "fixed_kwargs": {"token": marker}},
            "tags": [],
            "created_at": ROW_CREATED_AT,
        }
    )

    payload = await export_versioned_documents()
    assert payload["versions"][0]["body"]["fixed_kwargs"] == {"token": marker}

    pg.documents.clear()
    pg.versions.clear()
    report = await import_versioned_documents(payload)
    assert report.errors == []

    restored = next(v for v in pg.versions if v["document_id"] == 1 and v["version"] == 1)
    assert restored["body"]["fixed_kwargs"] == {"token": marker}
    # The preset's ownership record travels with its document row.
    assert next(d for d in pg.documents if d["id"] == 1)["ownership"] == _PRESET_OWNERSHIP


def test_versioned_documents_section_registered_secret():
    registry = BackupRegistry()
    register_core_sections(registry)
    section = next(s for s in registry.sections() if s.name == "versioned_documents")
    assert section.secret is True
