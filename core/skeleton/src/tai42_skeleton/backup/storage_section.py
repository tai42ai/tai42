"""The ``storage`` backup section: every stored file, its object and its ownership record.

A row restores through the store's own acts, its record claimed or held through its object's write, so a row the
store, a platform place or a holder refuses changes nothing and is reported. :func:`restored_texts` answers the texts
the restore in progress writes, for the checks that judge against what the restore leaves.
"""

from __future__ import annotations

import base64
import binascii
import logging
from contextlib import nullcontext
from functools import partial
from typing import Any, Final, Self

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic_core import PydanticCustomError
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport

from tai42_skeleton.backup.registry import (
    BackupMode,
    _empty_report,
    current_import_mode,
    defer_to_import_end,
    restored_view,
)
from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership
from tai42_skeleton.storage.stored_files import StoredFileClaimedError, create_stored_file, put_stored_file

logger = logging.getLogger(__name__)


class _StoredObjectEntry(BaseModel):
    """One stored file in the ``storage`` section: its bytes as UTF-8 text or base64, its content type, its record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content_text: str | None = None
    content_base64: str | None = None
    content_type: str | None = None
    ownership: StoredFileOwnership

    @model_validator(mode="before")
    @classmethod
    def _an_object(cls, value: object) -> object:
        if not isinstance(value, dict):
            raise PydanticCustomError("entry_type", "entry must be an object carrying content_text or content_base64")
        return value

    @model_validator(mode="after")
    def _exactly_one_content(self) -> Self:
        if (self.content_text is None) == (self.content_base64 is None):
            raise PydanticCustomError(
                "content_one_of", "entry must carry exactly one of content_text or content_base64"
            )
        return self


def _stored_object_entry(data: bytes, content_type: str | None, ownership: StoredFileOwnership) -> dict[str, Any]:
    # Strict UTF-8 is the store's own definition of text; the decode is lossless, so
    # ``content_text`` reproduces the bytes exactly.
    owned = {"content_type": content_type, "ownership": ownership.model_dump(mode="json")}
    try:
        return {"content_text": data.decode("utf-8"), **owned}
    except UnicodeDecodeError:
        return {"content_base64": base64.b64encode(data).decode("ascii"), **owned}


async def _export_storage() -> dict[str, dict[str, Any]]:
    """Every stored file, by its record, with its object read from the provider: the platform's dump, no reach asked."""
    provider = tai42_app.storage.resource_manager.provider
    payload: dict[str, dict[str, Any]] = {}
    for path, ownership in await stored_file_ownership().read_all():
        try:
            stored = await provider.load_object(path)
        except FileNotFoundError as exc:
            raise RuntimeError(f"stored file {path!r} has an ownership record but no object in the store") from exc
        payload[path] = _stored_object_entry(stored.data, stored.content_type, ownership)
    return payload


def _reject_template(report: BackupSectionReport, path: str, reason: object) -> None:
    # A per-path rejection is recorded loudly and the rest of the section still restores.
    report.errors.append(f"template {path!r}: {reason}")
    report.skipped += 1
    logger.warning("backup restore skipped template path %r: %s", path, reason)


class _StorageRowRefusedError(Exception):
    """A backup row the restore does not write, with the reason."""


def _storage_row_content(path: str, raw_entry: Any) -> tuple[bytes, _StoredObjectEntry]:
    """The bytes and the entry a backup row restores.

    A row the restore refuses raises :class:`_StorageRowRefusedError`.
    """
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path

    try:
        # An untrusted backup can carry a traversal key writing outside the store
        # root; guard each key BEFORE the write.
        safe_template_path(path)
    except UnsafeTemplatePathError as exc:
        raise _StorageRowRefusedError(str(exc)) from exc
    try:
        entry = _StoredObjectEntry.model_validate(raw_entry)
    except ValidationError as exc:
        raise _StorageRowRefusedError(refusals_text(_StoredObjectEntry, exc)) from exc
    if entry.content_text is not None:
        return entry.content_text.encode("utf-8"), entry
    try:
        return base64.b64decode(entry.content_base64 or "", validate=True), entry
    except binascii.Error as exc:
        raise _StorageRowRefusedError(f"content_base64 is not valid base64 ({exc})") from exc


def _accepted_storage_row(
    report: BackupSectionReport, path: str, raw_entry: Any
) -> tuple[bytes, _StoredObjectEntry] | None:
    """The bytes and the entry a backup row restores, or ``None`` after recording its refusal."""
    try:
        return _storage_row_content(path, raw_entry)
    except _StorageRowRefusedError as refused:
        _reject_template(report, path, refused)
        return None


_STORAGE: Final = "storage"

_StorageRow = tuple[str, bytes, _StoredObjectEntry]


async def _restore_storage_row(
    report: BackupSectionReport, mode: BackupMode, path: str, data: bytes, entry: _StoredObjectEntry
) -> None:
    """Restore one row as a stored file, its record claimed or held through its object's write, counted in ``report``.

    A key with no record is the stored file's create, refused where an object that is no stored
    file holds it; an existing stored file is left untouched in skip mode and, outside it, takes
    the backup's object, then its record, while its record is held, so a row refused at its
    object write, or by a configuration holding the file, changes nothing.
    A key on or under a platform place is refused, as is a key or content the provider refuses, and
    content a stored object that uses the text refuses.
    """
    from tai42_contract.storage import StoragePathConflictError

    from tai42_skeleton.template.errors import StoredTextRefusedError

    resource_manager = tai42_app.storage.resource_manager

    async def _write_object() -> None:
        await resource_manager.upload_bytes(path, data, entry.content_type)

    async def _remove_object() -> None:
        await resource_manager.delete_object(path, standing=nullcontext())

    try:
        if mode == "skip":
            await create_stored_file(path, entry.ownership, _write_object, _remove_object, standing=nullcontext())
            replaced = False
        else:
            replaced = await put_stored_file(path, entry.ownership, _write_object, _remove_object)
    except StoredFileClaimedError:
        # Skip mode: an existing stored file is left untouched.
        report.details["skipped_existing"] += 1
        return
    except (BadRequestError, ConflictError) as exc:
        # A key on or under a platform place, a key or content the provider refuses, a key
        # held by an object that is no stored file, or a file a configuration holds.
        _reject_template(report, path, exc)
        return
    except StoragePathConflictError as exc:
        # A key colliding with stored objects: a directory still holding objects, or a file above it.
        _reject_template(report, path, exc)
        return
    except StoredTextRefusedError as exc:
        # A stored object that uses the text refuses this content for it.
        _reject_template(report, path, exc)
        return
    if replaced:
        report.updated += 1
    else:
        report.created += 1


async def _lowering_rows(rows: list[_StorageRow]) -> set[str]:
    """The paths of ``rows`` that would leave an existing stored file shared with ``*`` not shared with it."""
    if not rows:
        return set()
    records = await stored_file_ownership().get_many([path for path, _data, _entry in rows])
    return {
        path
        for path, _data, entry in rows
        if (record := records.get(path)) is not None
        and record.shared_with_everyone
        and not entry.ownership.shared_with_everyone
    }


async def _restore_lowering_rows(rows: list[_StorageRow], report: BackupSectionReport) -> None:
    for path, data, entry in rows:
        await _restore_storage_row(report, "overwrite", path, data, entry)


async def _import_storage(payload: dict[str, Any]) -> BackupSectionReport:
    """Restore each row as a stored file (:func:`_restore_storage_row`); a row lowering a file's sharing at the end.

    Outside skip mode, a row that would leave an existing stored file shared with ``*`` not shared
    with it is deferred to the import's end, so it is decided against the configurations the
    restore leaves standing; every other row is restored here, before the sections that name
    stored files.
    """
    mode = current_import_mode()
    report = _empty_report()
    rows: list[_StorageRow] = []
    for path, raw_entry in payload.items():
        accepted = _accepted_storage_row(report, path, raw_entry)
        if accepted is not None:
            rows.append((path, *accepted))
    lowering = set() if mode == "skip" else await _lowering_rows(rows)
    for path, data, entry in rows:
        if path not in lowering:
            await _restore_storage_row(report, mode, path, data, entry)
    deferred = [row for row in rows if row[0] in lowering]
    if deferred:
        defer_to_import_end(_STORAGE, partial(_restore_lowering_rows, deferred))
    return report


async def restored_texts() -> dict[str, str]:
    """The UTF-8 texts the storage restore in progress writes, by path; ``{}`` outside one.

    Under ``skip`` a path that is a stored file when the restore began is left out: the restore keeps
    the stored file there.
    """
    return await restored_view(_STORAGE, _texts_written) or {}


async def _texts_written(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    rows: dict[str, bytes] = {}
    for path, raw_entry in payload.items():
        try:
            rows[path] = _storage_row_content(path, raw_entry)[0]
        except _StorageRowRefusedError:
            continue  # Never written: the stored object stays.
    if current_import_mode() == "skip":
        for path in await stored_file_ownership().get_many(list(rows)):
            del rows[path]
    texts: dict[str, str] = {}
    for path, data in rows.items():
        try:
            texts[path] = data.decode("utf-8")
        except UnicodeDecodeError:
            # Not text: its own write is refused by every template that reads it, so judging
            # against what is stored there now reaches the same answer.
            continue
    return texts


def register_storage_backup_section(registry: Any) -> None:
    """Register the ``storage`` section on ``registry``."""
    registry.register_section(_STORAGE, _export_storage, _import_storage)


__all__ = ["register_storage_backup_section", "restored_texts"]
