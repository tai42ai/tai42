"""Where a publication's bytes stand in storage: every key is made from the two tokens a version's body carries."""

from __future__ import annotations

from tai42_skeleton.storage.own_door_places import PUBLICATIONS_PLACE


def store_place(store: str) -> str:
    """The directory of every version published under the token ``store``."""
    return f"{PUBLICATIONS_PLACE.directory}/{store}"


def version_place(store: str, preview: str) -> str:
    """The directory of a ``files`` version's objects, one per file."""
    return f"{store_place(store)}/{preview}"


def version_file_key(store: str, preview: str, path: str) -> str:
    """The key of a ``files`` version's file at ``path``."""
    return f"{version_place(store, preview)}/{path}"


def app_archive_key(store: str, preview: str) -> str:
    """The key of an ``app`` version's one object, the tar of its folder."""
    return f"{version_place(store, preview)}.tar"


__all__ = ["app_archive_key", "store_place", "version_file_key", "version_place"]
