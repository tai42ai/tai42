"""The stored jq library: the ``.jq`` files under the stored directory ``jq-library``.

The files are plain jq, rendered once as their writer, each its owner's. The library of them and of the attached
templates' programs is built once and again when an eviction reaches it, and each principal's programs compose in their
view of it; every write of the files is one checked write.
"""

from tai42_skeleton.jq_library.holder import StoredJqLibrary
from tai42_skeleton.jq_library.places import (
    JQ_FILE_SUFFIX,
    LIBRARY_DIR_ID,
    LIBRARY_FILES_DIR_ID,
    TEMPLATE_FILES_DIR_ID,
    template_file_id,
    template_name,
    uploaded_file_id,
)
from tai42_skeleton.jq_library.reads import stored_text
from tai42_skeleton.jq_library.sources import library_sources
from tai42_skeleton.jq_library.writes import (
    LIBRARY_LOCK_NAME,
    JqLibraryChanges,
    LibraryWrite,
    StoredLibraryFiles,
    checked_library_files,
    checked_library_write,
    rendered_library_files,
    template_library_file,
)

__all__ = [
    "JQ_FILE_SUFFIX",
    "LIBRARY_DIR_ID",
    "LIBRARY_FILES_DIR_ID",
    "LIBRARY_LOCK_NAME",
    "TEMPLATE_FILES_DIR_ID",
    "JqLibraryChanges",
    "LibraryWrite",
    "StoredJqLibrary",
    "StoredLibraryFiles",
    "checked_library_files",
    "checked_library_write",
    "library_sources",
    "rendered_library_files",
    "stored_text",
    "template_file_id",
    "template_library_file",
    "template_name",
    "uploaded_file_id",
]
