"""The store-key checks every storage and template operation runs on a caller's key."""

from __future__ import annotations

from typing import Final, NamedTuple

from tai42_contract.storage import directory_prefix

from tai42_skeleton.marketplace.skill_files import INSTALLED_SKILLS_DIR_ID
from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.template.path_guard import UnsafeTemplatePathError, safe_template_path


class _OwnDoorPlace(NamedTuple):
    """A place of the store that its own doors alone write."""

    directory: str
    name: str
    doors: str


_OWN_DOOR_PLACES: Final = (
    _OwnDoorPlace(
        INSTALLED_SKILLS_DIR_ID,
        "the installed skills' place",
        "POST /api/marketplace/install, /update, /upgrade-all and /uninstall",
    ),
)


def checked_store_key(key: object) -> str:
    """Return ``key`` when it is a canonical store key; otherwise raise ``BadRequestError`` with the guard's message."""
    try:
        return safe_template_path(key)
    except UnsafeTemplatePathError as exc:
        raise BadRequestError(str(exc)) from exc


def writable_store_key(key: object) -> str:
    """Return ``key`` when a door's mutating act may write it; otherwise raise ``BadRequestError``.

    The key is canonical (:func:`checked_store_key`) and neither a place its own doors alone
    write nor under one.
    """
    checked = checked_store_key(key)
    for place in _OWN_DOOR_PLACES:
        if checked == place.directory or checked.startswith(directory_prefix(place.directory)):
            raise BadRequestError(
                f"'{checked}' is under {place.name} '{place.directory}', which is written only through {place.doors}"
            )
    return checked
