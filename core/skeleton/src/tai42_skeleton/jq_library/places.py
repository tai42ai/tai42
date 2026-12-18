"""Where the stored jq library lives: its directory, the two children each with one writer, and the ids of its files.

The library is every ``.jq`` file under the stored directory :data:`LIBRARY_DIR_ID`. The directory has two children:
:data:`LIBRARY_FILES_DIR_ID`, the uploaded library files, and :data:`TEMPLATE_FILES_DIR_ID`, the one file each state
template brings. The library's files are the platform's own objects: no stored file is written under the directory.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from tai42_contract.storage import directory_prefix
from tai42_kit.utils.data.jq_errors import JqLibraryError

__all__ = [
    "JQ_FILE_SUFFIX",
    "LIBRARY_DIR_ID",
    "LIBRARY_FILES_DIR_ID",
    "TEMPLATE_FILES_DIR_ID",
    "check_library_file_ids",
    "in_library_place",
    "place_file_id",
    "template_file_id",
    "template_name",
    "uploaded_file_id",
]

LIBRARY_DIR_ID: Final = "jq-library"
"""The stored directory the jq library is loaded from."""
LIBRARY_FILES_DIR_ID: Final = f"{LIBRARY_DIR_ID}/files"
"""Where the uploaded library files live, each under its own key."""
TEMPLATE_FILES_DIR_ID: Final = f"{LIBRARY_DIR_ID}/state-templates"
"""Where each state template's jq file lives."""

JQ_FILE_SUFFIX: Final = ".jq"
"""The suffix every stored jq library file's id ends with."""


def check_library_file_ids(file_ids: Iterable[str]) -> None:
    """Raise ``JqLibraryError`` where an id under the library directory is no ``.jq`` file."""
    stray = [file_id for file_id in file_ids if not file_id.endswith(JQ_FILE_SUFFIX)]
    if stray:
        raise JqLibraryError(f"jq library directory {LIBRARY_DIR_ID!r} holds files that are not .jq files: {stray}")


def in_library_place(resource_id: str) -> bool:
    """Whether ``resource_id`` is :data:`LIBRARY_DIR_ID` or a key under it."""
    return resource_id == LIBRARY_DIR_ID or resource_id.startswith(directory_prefix(LIBRARY_DIR_ID))


def uploaded_file_id(key: str) -> str:
    """The stored id of the uploaded library file ``key``, a store key relative to :data:`LIBRARY_FILES_DIR_ID`."""
    return f"{LIBRARY_FILES_DIR_ID}/{key}"


def place_file_id(key: str) -> str:
    """The stored id of the library file ``key``, a store key relative to :data:`LIBRARY_DIR_ID`.

    Raises ``ValueError`` for a key under neither child: an uploaded file under :data:`LIBRARY_FILES_DIR_ID`, or a
    template's jq file under :data:`TEMPLATE_FILES_DIR_ID`.
    """
    file_id = f"{LIBRARY_DIR_ID}/{key}"
    if file_id.startswith(f"{LIBRARY_FILES_DIR_ID}/") or template_name(file_id) is not None:
        return file_id
    raise ValueError(
        f"jq library file key {key!r} lies under neither {LIBRARY_FILES_DIR_ID!r} nor a template's jq file "
        f"{TEMPLATE_FILES_DIR_ID + '/<name>' + JQ_FILE_SUFFIX!r}"
    )


def template_file_id(name: str) -> str:
    """The stored id of the jq file of the state template ``name``."""
    return f"{TEMPLATE_FILES_DIR_ID}/{name}{JQ_FILE_SUFFIX}"


def template_name(file_id: str) -> str | None:
    """The state template whose jq file is ``file_id``; ``None`` for any other id.

    The inverse of :func:`template_file_id`.
    """
    head = f"{TEMPLATE_FILES_DIR_ID}/"
    if not file_id.startswith(head) or not file_id.endswith(JQ_FILE_SUFFIX):
        return None
    name = file_id[len(head) : -len(JQ_FILE_SUFFIX)]
    return name if name and "/" not in name else None
