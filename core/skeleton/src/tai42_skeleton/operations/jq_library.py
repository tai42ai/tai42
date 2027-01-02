"""Operations over the uploaded files of the stored jq library, each file its owner's.

The write is one checked jq library write (:func:`~tai42_skeleton.jq_library.writes.checked_library_write`): under the
fleet's library lock, the defs of the set, each file rendered once as the writer, are compiled in the writer's view of
the library the set makes, and every file it removes is checked deletable, before anything is written; a refusal is a
``422`` naming the file and def, with nothing written. The set then lands under one fleet eviction of the library.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, JqLibraryFileView
from tai42_contract.storage import StoragePathConflictError
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.jq_library.own_set import write_own_set
from tai42_skeleton.jq_library.ownership import rewrite_library_file_ownership, stored_library_file
from tai42_skeleton.jq_library.views import library_file_views
from tai42_skeleton.jq_library.writes import checked_library_files
from tai42_skeleton.operations._broadcast import fleet_fanout
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotSupportedError,
    OperationFailedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    USE_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.response_models.jq_library import JqLibraryFileList, JqLibraryFilesResult
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.template.errors import NoStorageProviderError


class JqLibraryFilesPut(BaseModel):
    """The whole set of the caller's jq library files, each text under its key."""

    files: dict[str, str]


@operation(
    summary="List the jq library files",
    tags=["jq-library"],
    errors=[NoStorageProviderError],
    response_model=JqLibraryFileList,
)
async def list_jq_library_files() -> list[JqLibraryFileView]:
    """The uploaded jq library files the caller owns or is shared, each with the copy the library builds from.

    The caller's own carry their text as typed too.
    """
    return await library_file_views()


@operation(
    summary="Replace your jq library files",
    tags=["jq-library"],
    destructive=True,
    errors=[
        BadRequestError,
        ConflictError,
        NoStorageProviderError,
        NotSupportedError,
        OperationFailedError,
        ValidationRejectedError,
        *dict.fromkeys((*OWNER_ACT_ERRORS, *USE_ERRORS)),
    ],
    request_model=JqLibraryFilesPut,
    response_model=JqLibraryFilesResult,
)
async def put_jq_library_files(files: Mapping[str, str]) -> dict[str, Any]:
    """Make the caller's own jq library files exactly ``files``, each text stored under its key.

    A key is a canonical store key ending ``.jq``, and no key is a directory of another. A key of a file another owns
    refuses the set. Each text is rendered once, as the caller, and the defs it renders to are the copy the library
    runs, stored beside the text as typed. Every def of these files is compiled in the caller's view of the library
    they make, and every file of the caller's absent from ``files`` is checked deletable, before anything is written;
    then those files are deleted and each new or changed one is written, under one fleet eviction of the library. A
    set that changes nothing writes and evicts nothing.
    """
    keys = _checked_files(files)
    require_storage_provider()
    try:
        async with template_door():
            result = await write_own_set(files)
    except JqLibraryError as exc:
        raise ValidationRejectedError(str(exc)) from exc
    except StoragePathConflictError as exc:
        raise ConflictError(f"cannot write the jq library files: {exc.conflicts_summary()}") from exc
    return {
        "written": result.written,
        "deleted": result.deleted,
        "kept": len(keys) - len(result.written),
        "fanout": None if result.fleet is None else fleet_fanout(result.fleet),
    }


async def _share(key: str, share_with: ShareWith | None) -> SharedRecordView:
    return await share_record(
        JQ_LIBRARY_FILE_KIND,
        key,
        share_with,
        read=lambda: stored_library_file(key),
        write=rewrite_library_file_ownership,
    )


@operation(
    summary="Share a jq library file",
    tags=["jq-library"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_jq_library_file(key: str, share_with: ShareWith) -> SharedRecordView:
    """Share the jq library file ``key`` with the principals named, or with ``*``, its owner's act."""
    return await _share(key, share_with)


@operation(
    summary="Unshare a jq library file",
    tags=["jq-library"],
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_jq_library_file(key: str) -> SharedRecordView:
    """Return the jq library file ``key`` to private, its owner's act."""
    return await _share(key, None)


def _checked_files(files: object) -> set[str]:
    try:
        return set(checked_library_files(files))
    except (TypeError, ValueError) as exc:
        raise BadRequestError(str(exc)) from exc
