"""Store-level backup export/import for the versioned-document Postgres tables.

Postgres is the durable source of truth, so these helpers operate at the SQL layer
directly — NOT through any typed view. The store is body-opaque and
``kind``-discriminated, so ONE section covers EVERY kind at once (presets, AC
policies, any future kind).

The export is a faithful row copy of BOTH ``versioned_documents`` (soft-deleted
ghosts included, so history survives) and ``versioned_document_versions``. A row's
``id`` is the exporting store's own: in the archive it only links a version to its
document, and a restore gives every row it adds an id of the target's. The opaque
``body`` JSON is judged by its kind's registrations alone, and is carried as it was
written, the order of an object's members included.

Registered ``secret=True`` (default-OFF in the export UI): the opaque bodies are
secret-bearing — the ``settings_profile`` kind stores env values verbatim,
secrets included (``SettingsProfileBody.env``).
"""

from __future__ import annotations

import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from psycopg import AsyncCursor
from psycopg.rows import TupleRow
from pydantic import ValidationError
from tai42_contract.backup import BackupSectionReport
from tai42_contract.states.errors import StatesError
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.backup.report import section_report
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone_per_configuration
from tai42_skeleton.tools.binding_save import is_binding_refusal
from tai42_skeleton.versioning.restore_checks import (
    RestoreChecker,
    RestoredLive,
    after_restore,
    body_reader,
    configuration_reader,
    is_history_only,
    restore_check_opener,
)

logger = logging.getLogger(__name__)


def _empty_report() -> BackupSectionReport:
    # ``skipped_existing`` (the documents left as they stand) is this section's own count, so
    # it rides ``details``.
    return BackupSectionReport(details={"skipped_existing": 0})


async def export_versioned_documents() -> dict[str, Any]:
    """Export every document row and every version row verbatim, both tables as they stood at one moment.

    Each keeps its ``id`` (the version-to-document link) and ``created_at`` is serialized. The
    ``body`` and ``ownership`` are carried as-is.
    """
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        await cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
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
    """A document's verdict by its kind's restore rules: its refusal, else what of it is restored.

    ``left_out`` holds the reason of each version that does not read, by number; ``configuration``
    is the configuration the document is, if any.
    """

    refusal: str | None = None
    left_out: dict[int, str] = field(default_factory=dict[int, str])
    configuration: tuple[str, list[TemplateRef]] | None = None


def _unread_versions(kind: str, bodies: dict[int, Any]) -> dict[int, str]:
    """Why each of ``bodies``, by version number, does not read as ``kind``'s; one that reads is absent."""
    reader = body_reader(kind)
    if reader is None:
        return {}
    unread: dict[int, str] = {}
    for number, body in bodies.items():
        try:
            reader.read(body)
        except ValidationError as exc:
            unread[number] = refusals_text(reader.model, exc, given=body)
    return unread


async def _check_document(
    document: dict[str, Any], versions: list[dict[str, Any]], checkers: dict[str, RestoreChecker]
) -> _Checked:
    """The versions that do not read as their kind's, its checker over the row and active body, its configuration.

    An active document whose active version row is absent from the backup has no text to restore and
    is refused, and so is any document whose active version does not read. Past that, a soft-deleted
    document (history, never live) passes unchecked, as does the body of a kind registering neither
    a checker nor a configuration reader. A row that does not parse as a document record, a
    checker's or the configuration's ``ValueError`` or a states binding refusal is the document's
    refusal; any other error propagates and fails the section.
    """
    bodies = {version["version"]: version["body"] for version in versions}
    active = document["active_version"]
    if document["is_active"] and active not in bodies:
        return _Checked(refusal=f"its active version {active} is not in the backup")
    unread = _unread_versions(document["kind"], bodies)
    if active in unread:
        return _Checked(refusal=f"its active version {active} does not read: {unread[active]}")
    if not document["is_active"]:
        return _Checked(left_out=unread)
    check = checkers.get(document["kind"])
    reader = configuration_reader(document["kind"])
    if check is None and reader is None:
        return _Checked(left_out=unread)
    body = bodies[active]
    try:
        record = DocumentRecord.model_validate(document)
    except ValidationError as exc:
        return _Checked(refusal=refusals_text(DocumentRecord, exc))
    try:
        if check is not None:
            await check(record, body)
        return _Checked(left_out=unread, configuration=None if reader is None else reader(record, body))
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
    """Restore the documents and their versions, every row under an id of this store's own.

    A live document is matched with the live one of its kind and name, a version by its document
    and number. A deleted document is history and never meets a live one: under both modes it is
    added, as deleted, unless a deleted one of its kind, name and creation time stands. A standing
    version is never changed.

    Under ``skip`` a standing live document and its history are left alone. Under ``overwrite`` it
    takes the archive's ownership, the versions whose number it lacks, and the archive's active
    text as its active one (:func:`_overwrite`), except for a history-only kind, whose standing
    document is left alone. The documents left alone count as ``skipped_existing``.

    Before any document is written, each one's version bodies are read by its kind's body reader,
    its kind's restore checker (:mod:`tai42_skeleton.versioning.restore_checks`) runs over the
    active one, and the stored files the documents' configurations name are held, in one hold,
    through the import's commit. A refused document and its version rows are skipped and reported as
    ``"<kind> <name>: <reason>"``; a version other than the active one that does not read is left
    out of a document written, reported as ``"<kind> <name>: version <n> is left out: <reason>"``;
    a check's or the hold's store or transport failure fails the section.

    Each kind's checker is opened before this import's connection and closed after its
    commit, so what it judges is held until the rows are stored. A check reads its stores on
    connections of its own while this import holds one, so a restore needs two connections of the
    database's pool at once.

    Everything is written in one transaction. Once it has committed, each kind whose live document
    was added or changed its active text runs its after-restore step, told their names in the
    archive's order; its lines are the report's ``notes``, its failures and a step's own raise are
    lines of ``errors``, and the next kind's step runs all the same.
    A version row of a document the archive does not hold raises ``ValueError`` before any write.
    """
    documents = payload.get("documents") or []
    histories = _versions_by_document(documents, payload.get("versions") or [])

    async with AsyncExitStack() as holds:
        checkers = await _open_checkers(holds, documents)
        restored = await _import_rows(documents, histories, mode, checkers, holds)
        section_report(restored.report)
        for kind in sorted(restored.added.keys() | restored.changed.keys()):
            run = after_restore(kind)
            if run is not None:
                live = RestoredLive(added=restored.added.get(kind, []), changed=restored.changed.get(kind, []))
                try:
                    outcome = await run(live)
                except Exception as exc:
                    text = error_text(exc)
                    logger.warning("the after-restore step of kind %r failed: %s", kind, text, exc_info=True)
                    restored.report.errors.append(f"{kind}: its after-restore step failed: {text}")
                    continue
                restored.report.notes.extend(outcome.notes)
                restored.report.errors.extend(outcome.errors)
    return restored.report


def _versions_by_document(
    documents: list[dict[str, Any]], versions: list[dict[str, Any]]
) -> dict[Any, list[dict[str, Any]]]:
    """The archive's version rows by the id of their document there; ``ValueError`` for one whose document is absent."""
    histories: dict[Any, list[dict[str, Any]]] = {document["id"]: [] for document in documents}
    for version in versions:
        if version["document_id"] not in histories:
            raise ValueError(
                f"the backup holds version {version['version']} of a document it does not hold "
                f"(id {version['document_id']})"
            )
        histories[version["document_id"]].append(version)
    return histories


@dataclass(frozen=True)
class _Restored:
    """What a restore committed: its report, and by kind the live documents it added or gave another text."""

    report: BackupSectionReport
    added: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    changed: dict[str, list[str]] = field(default_factory=dict[str, list[str]])


async def _import_rows(
    documents: list[dict[str, Any]],
    histories: dict[Any, list[dict[str, Any]]],
    mode: Literal["skip", "overwrite"],
    checkers: dict[str, RestoreChecker],
    holds: AsyncExitStack,
) -> _Restored:
    """Write the document and version rows in one transaction.

    The hold of the files the configurations name is entered on ``holds``, which outlives the commit.
    """
    restored = _Restored(report=_empty_report())
    report = restored.report
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
        conn.cursor() as cur,
    ):
        standing = await _standing_documents(cur)
        written = [document for document in documents if not standing.keeps(document, mode)]
        report.details["skipped_existing"] = len(documents) - len(written)

        checked = [await _check_document(document, histories[document["id"]], checkers) for document in written]
        # Taken before the first row lock and released after the commit: the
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
        for index, (document, verdict) in enumerate(zip(written, checked, strict=True)):
            refusal = verdict.refusal if verdict.refusal is not None else file_refusals.get(index)
            if refusal is not None:
                report.errors.append(f"{document['kind']} {document['name']!r}: {refusal}")
                report.skipped += 1
                continue
            for number, reason in verdict.left_out.items():
                report.errors.append(f"{document['kind']} {document['name']!r}: version {number} is left out: {reason}")
                report.skipped += 1
            kept = [version for version in histories[document["id"]] if version["version"] not in verdict.left_out]
            await _write_document(cur, restored, document, kept, mode)
    return restored


@dataclass(frozen=True)
class _Standing:
    """The documents the store held as the restore began: the live ones by name, the deleted ones by name and birth."""

    live: frozenset[tuple[str, str]]
    deleted: frozenset[tuple[str, str, datetime]]

    def keeps(self, document: dict[str, Any], mode: Literal["skip", "overwrite"]) -> bool:
        """Whether the restore leaves what stands for the archive's ``document`` alone."""
        name = (document["kind"], document["name"])
        if not document["is_active"]:
            return (*name, datetime.fromisoformat(document["created_at"])) in self.deleted
        return name in self.live and (mode == "skip" or is_history_only(document["kind"]))


async def _standing_documents(cur: AsyncCursor[TupleRow]) -> _Standing:
    await cur.execute("SELECT kind, name, is_active, created_at FROM versioned_documents")
    rows = await cur.fetchall()
    return _Standing(
        live=frozenset((kind, name) for kind, name, is_active, _created_at in rows if is_active),
        deleted=frozenset((kind, name, created_at) for kind, name, is_active, created_at in rows if not is_active),
    )


async def _write_document(
    cur: AsyncCursor[TupleRow],
    restored: _Restored,
    document: dict[str, Any],
    versions: list[dict[str, Any]],
    mode: Literal["skip", "overwrite"],
) -> None:
    """Write the archive's ``document``: over the live one of its kind and name in overwrite mode, else as a new one."""
    if mode == "overwrite" and document["is_active"]:
        await cur.execute(
            "SELECT id, active_version, ownership FROM versioned_documents "
            "WHERE kind = %s AND name = %s AND is_active FOR UPDATE",
            (document["kind"], document["name"]),
        )
        row = await cur.fetchone()
        if row is not None:
            if await _overwrite(cur, row, document, versions):
                restored.changed.setdefault(document["kind"], []).append(document["name"])
            restored.report.updated += 1
            return
    await cur.execute(
        "INSERT INTO versioned_documents (kind, name, active_version, is_active, created_at, ownership) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (
            document["kind"],
            document["name"],
            document["active_version"],
            document["is_active"],
            datetime.fromisoformat(document["created_at"]),
            _ownership_json(document),
        ),
    )
    ((document_id,),) = await cur.fetchall()
    await _add_versions(cur, document_id, versions)
    if document["is_active"]:
        restored.added.setdefault(document["kind"], []).append(document["name"])
    restored.report.created += 1


async def _overwrite(
    cur: AsyncCursor[TupleRow], row: TupleRow, document: dict[str, Any], versions: list[dict[str, Any]]
) -> bool:
    """Bring the live document ``row`` to the archive's ``document``; whether its active text changed.

    The versions whose number it lacks are added. Then the archive's active text becomes the active
    one: already so, the mark stays; standing under the archive's number, the mark moves there; that
    number holding another text here, the text is added as the next version and the mark moves to it.
    """
    document_id, active_version, ownership = row
    await cur.execute("SELECT version, body FROM versioned_document_versions WHERE document_id = %s", (document_id,))
    texts = {version: _text(body) for version, body in await cur.fetchall()}
    archived = {version["version"]: version for version in versions}
    await _add_versions(cur, document_id, [version for number, version in archived.items() if number not in texts])

    restored = archived[document["active_version"]]
    text = _text(restored["body"])
    mark = active_version
    if texts.get(active_version) != text:
        mark = document["active_version"]
        if texts.get(mark, text) != text:
            mark = max(texts.keys() | archived.keys()) + 1
            added = {**restored, "version": mark, "created_at": datetime.now(UTC).isoformat()}
            await _add_versions(cur, document_id, [added])
    if mark != active_version or ownership != document["ownership"]:
        await cur.execute(
            "UPDATE versioned_documents SET active_version = %s, ownership = %s WHERE id = %s",
            (mark, _ownership_json(document), document_id),
        )
    return mark != active_version


def _text(body: Any) -> str:
    """``body`` as its JSON text: two bodies are one text only with their members in one order."""
    return json.dumps(body)


def _ownership_json(document: dict[str, Any]) -> Json | None:
    return None if document["ownership"] is None else Json(document["ownership"])


async def _add_versions(cur: AsyncCursor[TupleRow], document_id: int, versions: list[dict[str, Any]]) -> None:
    for version in versions:
        await cur.execute(
            "INSERT INTO versioned_document_versions (document_id, version, body, tags, created_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            (
                document_id,
                version["version"],
                Json(version["body"]),
                list(version["tags"] or []),
                datetime.fromisoformat(version["created_at"]),
            ),
        )
