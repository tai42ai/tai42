"""The stored jq library: the ``.jq`` files under the stored directory ``jq-library``.

Their texts are loaded once and reloaded when an eviction reaches them, and each use renders them as its principal;
every write of them is one checked write.
"""

from tai42_skeleton.jq_library.holder import StoredJqLibrary, library_candidate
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
from tai42_skeleton.jq_library.writes import (
    LIBRARY_LOCK_NAME,
    JqLibraryChanges,
    LibraryWrite,
    checked_library_files,
    checked_library_write,
    library_after,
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
    "checked_library_files",
    "checked_library_write",
    "library_after",
    "library_candidate",
    "stored_text",
    "template_file_id",
    "template_library_file",
    "template_name",
    "uploaded_file_id",
]
