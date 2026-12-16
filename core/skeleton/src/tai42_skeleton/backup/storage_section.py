"""The ``storage`` backup section: every stored object outside the not-backed-up prefixes, by path.

A row carries the object's bytes as UTF-8 text (``content_text``) or as base64 (``content_base64``)
with its content type. A restore writes each accepted row through the resource manager's store
write, so every write check applies to it; a row refused by its path, its shape or a write check is
reported and skipped, and the rest of the section still restores. Under ``skip`` an object already
stored stays as it is.

:func:`restored_texts` answers the texts the storage restore in progress writes, so a check made
during the same import judges against the store as the restore leaves it.
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Iterator
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic_core import PydanticCustomError
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport

from tai42_skeleton.backup.registry import _empty_report, current_import_mode, restored_view
from tai42_skeleton.storage.prefix_marks import covering_prefix

logger = logging.getLogger(__name__)

_SECTION = "storage"


class _StoredObjectEntry(BaseModel):
    """One stored object in the ``storage`` section: its bytes as UTF-8 text or as base64, and its content type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content_text: str | None = None
    content_base64: str | None = None
    content_type: str | None = None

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


def _entry_problem(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" if error["loc"] else error["msg"]
        for error in exc.errors()
    )


def _stored_object_entry(data: bytes, content_type: str | None) -> dict[str, Any]:
    # Strict UTF-8 is the store's own definition of text; the decode is lossless, so
    # ``content_text`` reproduces the bytes exactly.
    try:
        return {"content_text": data.decode("utf-8"), "content_type": content_type}
    except UnicodeDecodeError:
        return {"content_base64": base64.b64encode(data).decode("ascii"), "content_type": content_type}


async def export_storage() -> dict[str, dict[str, Any]]:
    """Every stored object outside the not-backed-up prefixes, as a row by path."""
    resource_manager = tai42_app.storage.resource_manager
    not_backed_up = tai42_app.storage.not_backed_up_prefixes()
    payload: dict[str, dict[str, Any]] = {}
    for path in await resource_manager.list_resources():
        if covering_prefix(path, not_backed_up) is not None:
            continue
        data, content_type = await resource_manager.load_stored(path)
        payload[path] = _stored_object_entry(data, content_type)
    return payload


def _reject_template(report: BackupSectionReport, path: str, reason: object) -> None:
    # A per-path rejection is recorded loudly and the rest of the section still restores.
    report.errors.append(f"template {path!r}: {reason}")
    report.skipped += 1
    logger.warning("backup restore skipped template path %r: %s", path, reason)


class _RowRefusedError(Exception):
    """A backup row the restore does not write, with the reason."""


def _row_content(path: str, raw_entry: Any, not_backed_up: frozenset[str]) -> tuple[bytes, str | None]:
    """The bytes and content type a backup row restores; a row the restore refuses raises :class:`_RowRefusedError`."""
    from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path

    try:
        # An untrusted backup can carry a traversal key writing outside the store
        # root; guard each key BEFORE the write.
        safe_template_path(path)
    except UnsafeTemplatePathError as exc:
        raise _RowRefusedError(str(exc)) from exc
    prefix = covering_prefix(path, not_backed_up)
    if prefix is not None:
        raise _RowRefusedError(f"path is under {prefix!r}, which is marked not backed up")
    try:
        entry = _StoredObjectEntry.model_validate(raw_entry)
    except ValidationError as exc:
        raise _RowRefusedError(_entry_problem(exc)) from exc
    if entry.content_text is not None:
        return entry.content_text.encode("utf-8"), entry.content_type
    try:
        return base64.b64decode(entry.content_base64 or "", validate=True), entry.content_type
    except binascii.Error as exc:
        raise _RowRefusedError(f"content_base64 is not valid base64 ({exc})") from exc


def _rows(payload: dict[str, Any]) -> Iterator[tuple[str, tuple[bytes, str | None] | _RowRefusedError]]:
    """Each row of ``payload`` with the content it restores, or the reason the restore refuses it."""
    not_backed_up = tai42_app.storage.not_backed_up_prefixes()
    for path, raw_entry in payload.items():
        try:
            yield path, _row_content(path, raw_entry, not_backed_up)
        except _RowRefusedError as refused:
            yield path, refused


async def import_storage(payload: dict[str, Any]) -> BackupSectionReport:
    """Write every accepted row of ``payload`` through the store write, reporting each refusal."""
    from tai42_contract.storage import StoragePathConflictError

    from tai42_skeleton.template.errors import StoredTextRefusedError

    resource_manager = tai42_app.storage.resource_manager
    existing = set(await resource_manager.list_resources())
    mode = current_import_mode()
    report = _empty_report()
    for path, row in _rows(payload):
        if isinstance(row, _RowRefusedError):
            _reject_template(report, path, row)
            continue
        if path in existing and mode == "skip":
            # Existing object (keyed by path) left untouched.
            report.details["skipped_existing"] += 1
            continue
        data, content_type = row
        try:
            await resource_manager.upload_bytes(path, data, content_type)
        except StoragePathConflictError as exc:
            # A key colliding with a directory that still holds objects.
            _reject_template(report, path, exc)
            continue
        except StoredTextRefusedError as exc:
            # A stored object that uses the text refuses this content for it.
            _reject_template(report, path, exc)
            continue
        except UnicodeDecodeError:
            # A text-only store's bytes write strict-decodes UTF-8 and cannot hold this object.
            _reject_template(report, path, "the storage provider holds text only and cannot store this object")
            continue
        if path in existing:
            report.updated += 1
        else:
            report.created += 1
    return report


async def restored_texts() -> dict[str, str]:
    """The UTF-8 texts the storage restore in progress writes, by path; ``{}`` outside one.

    Under ``skip`` a path stored when the restore began is left out: the restore keeps the stored
    object there.
    """
    return await restored_view(_SECTION, _texts_written) or {}


async def _texts_written(payload: Any) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    mode = current_import_mode()
    existing = set(await tai42_app.storage.resource_manager.list_resources()) if mode == "skip" else set()
    texts: dict[str, str] = {}
    for path, row in _rows(payload):
        if isinstance(row, _RowRefusedError) or (path in existing and mode == "skip"):
            continue  # Never written: the stored object stays.
        try:
            texts[path] = row[0].decode("utf-8")
        except UnicodeDecodeError:
            # Not text: its own write is refused by every template that reads it, so judging
            # against what is stored there now reaches the same answer.
            continue
    return texts


__all__ = ["export_storage", "import_storage", "restored_texts"]
