"""Where the stored jq library lives: its directory, the two children each with one writer, and the ids of its files.

The library is every ``.jq`` file under the stored directory :data:`LIBRARY_DIR_ID`. The directory has two children:
:data:`LIBRARY_FILES_DIR_ID`, the uploaded library files, and :data:`TEMPLATE_FILES_DIR_ID`, the one file each state
template brings.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "JQ_FILE_SUFFIX",
    "LIBRARY_DIR_ID",
    "LIBRARY_FILES_DIR_ID",
    "TEMPLATE_FILES_DIR_ID",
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


def uploaded_file_id(key: str) -> str:
    """The stored id of the uploaded library file ``key``, a store key relative to :data:`LIBRARY_FILES_DIR_ID`."""
    return f"{LIBRARY_FILES_DIR_ID}/{key}"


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
