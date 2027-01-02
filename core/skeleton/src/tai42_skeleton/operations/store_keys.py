"""The store-key checks every storage and template operation runs on a caller's key."""

from __future__ import annotations

from typing import Final

from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path

from tai42_skeleton.marketplace.skill_files import INSTALLED_SKILLS_DIR_ID
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.storage.own_door_places import OwnDoorPlace

_OWN_DOOR_PLACES: Final = (
    OwnDoorPlace(
        INSTALLED_SKILLS_DIR_ID,
        "the installed skills' place",
        (
            "POST /api/marketplace/install, /update, /upgrade-all, /uninstall"
            " and the storage section of POST /api/backup/import"
        ),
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

    The key is canonical (:func:`checked_store_key`) and neither on nor under a place where
    stored files live but only that place's own doors write.
    """
    checked = checked_store_key(key)
    for place in _OWN_DOOR_PLACES:
        if place.holds(checked):
            raise BadRequestError(place.refusal(checked))
    return checked
