"""Operations that write the stored jq library's uploaded files.

The write is one checked jq library write (:func:`~tai42_skeleton.jq_library.checked_library_write`): under the
fleet's library lock, the library the set makes as the writer renders its files is verified, every stored jq program
a referee answers for compiles against it, and every file it removes is checked deletable, before anything is
written; a refusal is a ``422`` naming the file and def, or the stored programs it breaks, with nothing written. The
set then lands under one fleet eviction of the library.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel
from tai42_contract.storage import StoragePathConflictError
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.jq_library import (
    LIBRARY_FILES_DIR_ID,
    JqLibraryChanges,
    checked_library_files,
    checked_library_write,
    uploaded_file_id,
)
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    NotSupportedError,
    OperationFailedError,
    ValidationRejectedError,
    operation,
)
from tai42_skeleton.operations._broadcast import fleet_fanout
from tai42_skeleton.operations.response_models.jq_library import JqLibraryFilesResult
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.template.errors import NoStorageProviderError


class JqLibraryFilesPut(BaseModel):
    """The whole set of uploaded jq library files, each text under its key."""

    files: dict[str, str]


@operation(
    summary="Replace the jq library files",
    tags=["jq-library"],
    destructive=True,
    errors=[
        BadRequestError,
        ConflictError,
        NoStorageProviderError,
        NotSupportedError,
        OperationFailedError,
        ValidationRejectedError,
    ],
    request_model=JqLibraryFilesPut,
    response_model=JqLibraryFilesResult,
)
async def put_jq_library_files(files: Mapping[str, str]) -> dict[str, Any]:
    """Make the uploaded jq library files exactly ``files``, each text stored under its key.

    A key is a canonical store key ending ``.jq``, and no key is a directory of another. The library these files
    make together with the state templates' files is verified, every stored jq program checked against it, and every
    stored file absent from ``files`` checked deletable, before anything is written; then those files are deleted
    and each new or changed text is written, under one fleet eviction of the library. A set that changes nothing
    writes and evicts nothing.
    """
    keys = _checked_files(files)
    require_storage_provider()
    try:
        async with template_door(), checked_library_write(lambda stored: _set_changes(stored, files)) as write:
            fleet = await write.commit()
    except JqLibraryError as exc:
        raise ValidationRejectedError(str(exc)) from exc
    except StoragePathConflictError as exc:
        raise ConflictError(f"cannot write the jq library files: {exc.conflicts_summary()}") from exc
    changed = {file_id.removeprefix(f"{LIBRARY_FILES_DIR_ID}/"): text for file_id, text in write.changes.items()}
    written = sorted(key for key, text in changed.items() if text is not None)
    return {
        "written": written,
        "deleted": sorted(key for key, text in changed.items() if text is None),
        "kept": len(keys) - len(written),
        "fanout": None if fleet is None else fleet_fanout(fleet),
    }


def _set_changes(stored: frozenset[str], files: Mapping[str, str]) -> JqLibraryChanges:
    """The changes that make the uploaded files under :data:`LIBRARY_FILES_DIR_ID` exactly ``files``."""
    changes: dict[str, str | None] = {
        file_id: None for file_id in stored if file_id.startswith(f"{LIBRARY_FILES_DIR_ID}/")
    }
    changes.update({uploaded_file_id(key): text for key, text in files.items()})
    return changes


def _checked_files(files: object) -> set[str]:
    try:
        return set(checked_library_files(files))
    except (TypeError, ValueError) as exc:
        raise BadRequestError(str(exc)) from exc
