"""Store-level backup export/import for the versioned-document Postgres tables.

Postgres is the durable source of truth, so these helpers operate at the SQL layer
directly — NOT through any typed view. The store is body-opaque and
``kind``-discriminated, so ONE section covers EVERY kind at once (presets, AC
policies, any future kind).

The export is a faithful row copy of BOTH ``versioned_documents`` (soft-deleted
ghosts included, so history survives) and ``versioned_document_versions``. Each
row's synthetic ``id`` is carried verbatim so the ``document_id`` foreign key
survives the round-trip; the opaque ``body`` JSON is never inspected, and is
carried as it was written, the order of an object's members included.

Registered ``secret=True`` (default-OFF in the export UI): the opaque bodies are
secret-bearing — the ``settings_profile`` kind stores env values verbatim,
secrets included (``SettingsProfileBody.env``).
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import AsyncCursor
from psycopg.rows import TupleRow
from pydantic import ValidationError
from tai42_contract.backup import BackupSectionReport
from tai42_contract.states.errors import StatesError
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient, read_connection
from tai42_kit.db import component_store_settings
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone_per_configuration
from tai42_skeleton.tools.binding_save import is_binding_refusal
from tai42_skeleton.versioning.restore_checks import RestoreChecker, configuration_reader, restore_check_opener


def _empty_report() -> BackupSectionReport:
    # ``skipped_existing`` (rows left untouched under ``skip``) is this section's own
    # count, so it rides ``details``.
    return BackupSectionReport(details={"skipped_existing": 0})


async def export_versioned_documents() -> dict[str, Any]:
    """Export every document row and every version row verbatim.

    Each keeps its synthetic ``id`` (so the version-to-document link survives) and ``created_at`` is
    serialized. The ``body`` and ``ownership`` are carried as-is.
    """
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        read_connection(pool) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            "SELECT id, kind, name, active_version, is_active, created_at, ownership "
            "FROM versioned_documents ORDER BY id"
        )
        documents = [
            {
                "id": doc_id,
                "kind": kind,
                "name": name,
                "active_version": active_version,
                "is_active": is_active,
                "created_at": created_at.isoformat(),
                "ownership": ownership,
            }
            for doc_id, kind, name, active_version, is_active, created_at, ownership in await cur.fetchall()
        ]
        await cur.execute(
            "SELECT id, document_id, version, body, tags, created_at FROM versioned_document_versions ORDER BY id"
        )
        versions = [
            {
                "id": version_id,
                "document_id": document_id,
                "version": version,
                "body": body,
                "tags": list(tags or []),
                "created_at": created_at.isoformat(),
            }
            for version_id, document_id, version, body, tags, created_at in await cur.fetchall()
        ]
    return {"documents": documents, "versions": versions}


@dataclass(frozen=True)
class _Checked:
    """A document's verdict by its kind's restore rules: its refusal, else the configuration it is, if any."""

    refusal: str | None = None
    configuration: tuple[str, list[TemplateRef]] | None = None


async def _check_document(
    document: dict[str, Any], bodies: dict[tuple[Any, Any], Any], checkers: dict[str, RestoreChecker]
) -> _Checked:
    """The document kind's restore checker over its row and active body, and the configuration it is.

    A kind registering neither a checker nor a configuration reader, and a soft-deleted document
    (history, never live), pass unchecked. An active document whose active version row is absent
    from the backup cannot be judged and is refused. A row that does not parse as a document
    record, a checker's or the configuration's ``ValueError`` or a states binding refusal is the
    document's refusal; any other error propagates and fails the section.
    """
    check = checkers.get(document["kind"])
    reader = configuration_reader(document["kind"])
    if (check is None and reader is None) or not document["is_active"]:
        return _Checked()
    body = bodies.get((document["id"], document["active_version"]))
    if body is None:
        return _Checked(refusal=f"its active version {document['active_version']} is not in the backup")
    try:
        record = DocumentRecord.model_validate(document)
    except ValidationError as exc:
        return _Checked(refusal=refusals_text(DocumentRecord, exc))
    try:
        if check is not None:
            await check(record, body)
        return _Checked(configuration=None if reader is None else reader(record, body))
    except ValueError as exc:
        return _Checked(refusal=str(exc))
    except StatesError as exc:
        if not is_binding_refusal(exc):
            raise
        return _Checked(refusal=str(exc))


async def _open_checkers(stack: AsyncExitStack, documents: list[dict[str, Any]]) -> dict[str, RestoreChecker]:
    """Open on ``stack`` the restore checker of every kind among ``documents`` that registers one."""
    checkers: dict[str, RestoreChecker] = {}
    for kind in sorted({document["kind"] for document in documents}):
        opener = restore_check_opener(kind)
        if opener is not None:
            checkers[kind] = await stack.enter_async_context(opener())
    return checkers


async def import_versioned_documents(
    payload: dict[str, Any], mode: Literal["skip", "overwrite"] = "skip"
) -> BackupSectionReport:
    """Restore document + version rows under their original ids.

    Keyed by row ``id`` (documents counted; versions follow their document): under
    ``overwrite`` every row is an ``ON CONFLICT (id) DO UPDATE`` (idempotent); under
    ``skip`` an already-present id is left untouched (documents counted
    ``skipped_existing``) while new rows still restore. Before any document is written, each
    one's kind's restore checker (:mod:`tai42_skeleton.versioning.restore_checks`) runs over its
    active version body, and the stored files the documents' configurations name are held, in
    one hold, through the import's commit: a refused document and its version rows are skipped
    and reported as ``"<kind> <name>: <reason>"``, and a check's or the hold's store or transport
    failure fails the section. Each kind's checker is opened before this import's connection and
    closed after its commit, so what it judges is held until the rows are stored. A check reads its
    stores on connections of its own while this import holds one, so a restore needs two
    connections of the database's pool at once.
    Documents are written before versions so the ``document_id`` foreign key is satisfied;
    afterward both ``BIGSERIAL`` sequences are advanced past the largest restored id so a later
    insert cannot collide with a restored row.
    """
    report = _empty_report()
    documents = payload.get("documents") or []
    versions = payload.get("versions") or []

    async with AsyncExitStack() as holds:
        checkers = await _open_checkers(holds, documents)
        await _import_rows(report, documents, versions, mode, checkers, holds)
    return report


async def _import_rows(
    report: BackupSectionReport,
    documents: list[dict[str, Any]],
    versions: list[dict[str, Any]],
    mode: Literal["skip", "overwrite"],
    checkers: dict[str, RestoreChecker],
    holds: AsyncExitStack,
) -> None:
    """Write the document and version rows on one connection, committed when it closes.

    The hold of the files the configurations name is entered on ``holds``, which outlives the commit.
    """
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.cursor() as cur,
    ):
        # Pre-existing ids classify created vs updated; drives the counts only.
        await cur.execute("SELECT id FROM versioned_documents")
        existing = {row[0] for row in await cur.fetchall()}
        await cur.execute("SELECT id FROM versioned_document_versions")
        existing_versions = {row[0] for row in await cur.fetchall()}

        bodies = {(version["document_id"], version["version"]): version["body"] for version in versions}
        written: list[dict[str, Any]] = []
        for document in documents:
            if document["id"] in existing and mode == "skip":
                report.details["skipped_existing"] += 1
                continue
            written.append(document)
        checked = [await _check_document(document, bodies, checkers) for document in written]
        # Taken before the first row lock and released after the connection's commit: the
        # record-then-row order every hold of a role's files takes.
        file_refusals = await holds.enter_async_context(
            hold_files_shared_with_everyone_per_configuration(
                {
                    index: verdict.configuration
                    for index, verdict in enumerate(checked)
                    if verdict.configuration is not None
                }
            )
        )
        refused: set[Any] = set()
        for index, (document, verdict) in enumerate(zip(written, checked, strict=True)):
            refusal = verdict.refusal if verdict.refusal is not None else file_refusals.get(index)
            if refusal is not None:
                report.errors.append(f"{document['kind']} {document['name']!r}: {refusal}")
                report.skipped += 1
                refused.add(document["id"])
                continue
            await cur.execute(
                "INSERT INTO versioned_documents (id, kind, name, active_version, is_active, created_at, ownership) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE "
                "SET kind = EXCLUDED.kind, "
                "    name = EXCLUDED.name, "
                "    active_version = EXCLUDED.active_version, "
                "    is_active = EXCLUDED.is_active, "
                "    created_at = EXCLUDED.created_at, "
                "    ownership = EXCLUDED.ownership",
                (
                    document["id"],
                    document["kind"],
                    document["name"],
                    document["active_version"],
                    document["is_active"],
                    datetime.fromisoformat(document["created_at"]),
                    None if document["ownership"] is None else Json(document["ownership"]),
                ),
            )
            if document["id"] in existing:
                report.updated += 1
            else:
                report.created += 1

        for version in versions:
            if version["document_id"] in refused:
                # A refused document restores none of its history.
                continue
            if version["id"] in existing_versions and mode == "skip":
                # An existing version row is immutable history; leave it as it stands.
                continue
            await cur.execute(
                "INSERT INTO versioned_document_versions (id, document_id, version, body, tags, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE "
                "SET document_id = EXCLUDED.document_id, "
                "    version = EXCLUDED.version, "
                "    body = EXCLUDED.body, "
                "    tags = EXCLUDED.tags, "
                "    created_at = EXCLUDED.created_at",
                (
                    version["id"],
                    version["document_id"],
                    version["version"],
                    Json(version["body"]),
                    list(version["tags"] or []),
                    datetime.fromisoformat(version["created_at"]),
                ),
            )

        await _advance_sequences(cur, restored_documents=bool(documents), restored_versions=bool(versions))


async def _advance_sequences(cur: AsyncCursor[TupleRow], *, restored_documents: bool, restored_versions: bool) -> None:
    """Advance each restored table's serial sequence past its largest id; a table nothing was restored to is left.

    Guarded on a restore so ``setval`` never sees a NULL ``MAX(id)``.
    """
    if restored_documents:
        await cur.execute(
            "SELECT setval(pg_get_serial_sequence('versioned_documents', 'id'), "
            "(SELECT MAX(id) FROM versioned_documents))"
        )
    if restored_versions:
        await cur.execute(
            "SELECT setval(pg_get_serial_sequence('versioned_document_versions', 'id'), "
            "(SELECT MAX(id) FROM versioned_document_versions))"
        )
