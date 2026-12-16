"""The store-key checks every storage and template operation runs on a caller's key."""

from __future__ import annotations

from tai42_skeleton.jq_library import LIBRARY_DIR_ID
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path


def checked_store_key(key: object) -> str:
    """Return ``key`` when it is a canonical store key; otherwise raise ``BadRequestError`` with the guard's message."""
    try:
        return safe_template_path(key)
    except UnsafeTemplatePathError as exc:
        raise BadRequestError(str(exc)) from exc


def writable_store_key(key: object) -> str:
    """Return ``key`` when a general store door may write or delete it; otherwise raise ``BadRequestError``.

    The key is a canonical store key outside the jq library's place, which only the jq library's own doors write.
    """
    checked = checked_store_key(key)
    if checked == LIBRARY_DIR_ID or checked.startswith(f"{LIBRARY_DIR_ID}/"):
        raise BadRequestError(
            f"{checked!r} is under the jq library's place {LIBRARY_DIR_ID!r}, which is written only through "
            "PUT /api/jq-library/files and PUT /api/state-templates/{name}"
        )
    return checked
