"""Store-level versioned-document backup: the two-table SQL round-trip.

Postgres is faked at the kit ``client_ctx`` seam (a stateful in-memory model of
the ``versioned_documents`` + ``versioned_document_versions`` tables) so the
export/import SQL is exercised with no real database. The section is registered
``secret=True`` and is kind-agnostic — ONE section carries EVERY kind — which the
round-trip pins by populating rows across two kinds.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from importlib import import_module
from typing import Any, Literal

import pytest

from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.backup.sections import register_core_sections
from tai42_skeleton.versioning.backup import export_versioned_documents, import_versioned_documents

from ._backup_pg import (
    ROW_CREATED_AT,
    FakeVersioningBackupPg,
    seed_versioned_documents,
)

import_module("tai42_skeleton.access_control.policy_store")  # registers the access policies' kind
import_module("tai42_skeleton.access_control.role_audit")  # registers the role audit's kind

_PRESET_OWNERSHIP = {"owner": "alice", "visibility": "shared", "shared_with": ["bob"], "enabled": False}


def _histories(documents: list[dict], versions: list[dict]) -> list[tuple[dict, list[dict]]]:
    """Each document with its version rows, every row without the ids its store gave it."""
    return [
        (
            {field: value for field, value in document.items() if field != "id"},
            [
                {field: value for field, value in version.items() if field not in ("id", "document_id")}
                for version in versions
                if version["document_id"] == document["id"]
            ],
        )
        for document in documents
    ]


def _stage(
    pg: FakeVersioningBackupPg,
    kind: str,
    name: str,
    texts: dict[int, Any],
    *,
    active: int,
    is_active: bool = True,
    created_at: datetime = ROW_CREATED_AT,
) -> None:
    """Add the document ``name`` of ``kind`` holding ``texts`` by version number, under the store's next ids."""
    doc_id = max((d["id"] for d in pg.documents), default=0) + 1
    pg.documents.append(
        {
            "id": doc_id,
            "kind": kind,
            "name": name,
            "active_version": active,
            "is_active": is_active,
            "created_at": created_at,
            "ownership": None,
        }
    )
    for number, body in texts.items():
        pg.versions.append(
            {
                "id": max((v["id"] for v in pg.versions), default=0) + 1,
                "document_id": doc_id,
                "version": number,
                "body": body,
                "tags": [],
                "created_at": created_at,
            }
        )


def _held(pg: FakeVersioningBackupPg, kind: str, name: str) -> tuple[int, dict[int, Any]]:
    """The live document ``name`` of ``kind``: its active version's number and its texts by number."""
    (document,) = [d for d in pg.documents if (d["kind"], d["name"]) == (kind, name) and d["is_active"]]
    texts = {v["version"]: v["body"] for v in pg.versions if v["document_id"] == document["id"]}
    return document["active_version"], texts


async def _archive(source: FakeVersioningBackupPg, pg: FakeVersioningBackupPg) -> dict[str, Any]:
    """``source``'s rows exported, ``pg`` left holding what it held."""
    held = pg.documents, pg.versions
    pg.documents, pg.versions = source.documents, source.versions
    payload = await export_versioned_documents()
    pg.documents, pg.versions = held
    return payload


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_restore_matches_by_name_and_never_by_row_number(
    pg: FakeVersioningBackupPg, mode: Literal["skip", "overwrite"]
) -> None:
    source = FakeVersioningBackupPg()
    later = ROW_CREATED_AT + timedelta(days=1)
    _stage(source, "record", "a", {1: "gone"}, active=1, is_active=False)
    _stage(source, "record", "a", {1: "a1"}, active=1, created_at=later)
    payload = await _archive(source, pg)
    # What stands here under the archive's row numbers is other documents: one added and one remade since.
    _stage(pg, "record", "added", {1: "new"}, active=1)
    _stage(pg, "record", "a", {1: "remade"}, active=1, created_at=later + timedelta(days=1))

    first = await import_versioned_documents(payload, mode)

    assert first.errors == []
    assert _held(pg, "record", "added") == (1, {1: "new"})
    restored = (1, {1: "remade"}) if mode == "skip" else (2, {1: "remade", 2: "a1"})
    assert _held(pg, "record", "a") == restored
    assert [(d["name"], d["created_at"]) for d in pg.documents if not d["is_active"]] == [("a", ROW_CREATED_AT)]

    stored = copy.deepcopy((pg.documents, pg.versions))
    again = await import_versioned_documents(payload, mode)
    assert (again.created, again.errors) == (0, [])
    assert (pg.documents, pg.versions) == stored


@pytest.mark.parametrize(
    ("archived", "standing", "restored"),
    [
        pytest.param(((1, {1: "a"})), ((3, {1: "a", 2: "b", 3: "c"})), (1, {1: "a", 2: "b", 3: "c"}), id="moved-on"),
        pytest.param(((2, {1: "a", 2: "b", 3: "c"})), ((1, {1: "a"})), (2, {1: "a", 2: "b", 3: "c"}), id="rolled-back"),
        pytest.param(((1, {1: "a"})), ((2, {1: "x", 2: "a"})), (2, {1: "x", 2: "a"}), id="already-active"),
        pytest.param(((1, {1: "a"})), ((1, {1: "x"})), (2, {1: "x", 2: "a"}), id="another-text"),
        pytest.param(((1, {1: {"m": 1, "n": 2}})), ((1, {1: {"n": 2, "m": 1}})), None, id="another-member-order"),
    ],
)
async def test_an_overwriting_restore_makes_the_archive_s_active_text_the_active_one_once(
    pg: FakeVersioningBackupPg, archived: Any, standing: Any, restored: Any
) -> None:
    source = FakeVersioningBackupPg()
    _stage(source, "record", "a", archived[1], active=archived[0])
    payload = await _archive(source, pg)
    _stage(pg, "record", "a", standing[1], active=standing[0])

    report = await import_versioned_documents(payload, "overwrite")

    assert (report.updated, report.errors) == (1, [])
    active, texts = _held(pg, "record", "a")
    assert json.dumps(texts[active]) == json.dumps(archived[1][archived[0]])
    if restored is not None:
        assert (active, texts) == restored
    # A standing version is never changed.
    assert {number: json.dumps(texts[number]) for number in standing[1]} == {
        number: json.dumps(body) for number, body in standing[1].items()
    }

    stored = copy.deepcopy((pg.documents, pg.versions))
    await import_versioned_documents(payload, "overwrite")
    assert (pg.documents, pg.versions) == stored


@pytest.mark.parametrize("kind", ["ac_policy", "role_audit"])
async def test_a_standing_history_only_document_is_left_alone_by_an_overwriting_restore(
    pg: FakeVersioningBackupPg, kind: str
) -> None:
    source = FakeVersioningBackupPg()
    _stage(source, kind, "h", {1: "then", 2: "archived"}, active=2)
    payload = await _archive(source, pg)
    _stage(pg, kind, "h", {1: "then", 3: "later"}, active=3)

    report = await import_versioned_documents(payload, "overwrite")

    assert (report.updated, report.details["skipped_existing"], report.errors) == (0, 1, [])
    assert _held(pg, kind, "h") == (3, {1: "then", 3: "later"})


async def test_an_overwriting_restore_gives_a_standing_document_the_archive_s_ownership(
    pg: FakeVersioningBackupPg,
) -> None:
    source = FakeVersioningBackupPg()
    _stage(source, "record", "a", {1: "a"}, active=1)
    source.documents[0]["ownership"] = _PRESET_OWNERSHIP
    payload = await _archive(source, pg)
    _stage(pg, "record", "a", {1: "a"}, active=1)

    await import_versioned_documents(payload, "overwrite")

    assert pg.documents[0]["ownership"] == _PRESET_OWNERSHIP


async def test_a_version_of_a_document_the_backup_does_not_hold_fails_the_restore_before_any_write(
    pg: FakeVersioningBackupPg,
) -> None:
    source = FakeVersioningBackupPg()
    _stage(source, "record", "a", {1: "a"}, active=1)
    _stage(source, "record", "b", {1: "b"}, active=1)
    payload = await _archive(source, pg)
    del payload["documents"][1]

    with pytest.raises(ValueError, match=r"^the backup holds version 1 of a document it does not hold \(id 2\)$"):
        await import_versioned_documents(payload)

    assert (pg.documents, pg.versions) == ([], [])


async def test_a_document_created_while_the_export_reads_is_in_neither_table_of_it(pg: FakeVersioningBackupPg) -> None:
    _stage(pg, "record", "a", {1: "a"}, active=1)
    pg.after_documents_read = lambda: _stage(pg, "record", "b", {1: "b"}, active=1)

    payload = await export_versioned_documents()

    assert [d["name"] for d in payload["documents"]] == ["a"]
    assert [v["body"] for v in payload["versions"]] == ["a"]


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
    # active_version pointer and is_active flag intact, each version under its own document.
    assert _histories(pg.documents, pg.versions) == _histories(original_docs, original_versions)

    # Wipe → import is all-new.
    assert report.created == 3
    assert report.updated == 0
    assert report.errors == []


async def test_backup_reimport_over_existing_is_idempotent(pg: FakeVersioningBackupPg):
    seed_versioned_documents(pg)
    payload = await export_versioned_documents()

    # Re-import over the already-present rows under overwrite: the live record is matched and
    # brought to the text it holds; the policy history and the deleted record are left alone.
    report = await import_versioned_documents(payload, "overwrite")

    assert report.created == 0
    assert report.updated == 1
    assert report.details["skipped_existing"] == 2
    assert len(pg.documents) == 3
    assert len(pg.versions) == 6


async def test_backup_reimport_under_skip_leaves_existing(pg: FakeVersioningBackupPg):
    seed_versioned_documents(pg)
    payload = await export_versioned_documents()

    # Re-import over the already-present rows under skip (the default): each standing
    # document is a clean skip, and the tables are unchanged.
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
