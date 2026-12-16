"""The platform's marker file kept out of the files verbs, on every provider.

The marker (:data:`~tai42_contract.sandbox.SESSION_MARKER_NAME`) sits at the workspace root. No
files verb serves or writes it: a put or a get at its path, the put's alone or as an entry of a
tar, is refused with :class:`~tai42_contract.sandbox.SandboxPlatformPathError`, and a listing or a
directory get of the root carries it not. Paths here are contained absolute paths, every symbolic
link on them followed.
"""

from __future__ import annotations

import posixpath

from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxDirEntry, SandboxPlatformPathError


def marker_path(root: str) -> str:
    """The marker's path on the disk whose root is ``root``."""
    return posixpath.join(root, SESSION_MARKER_NAME)


def check_not_marker(target: str, *, root: str, path: str) -> None:
    """Refuse ``path``, resolved to ``target``, where it is the marker's path."""
    if target == marker_path(root):
        raise SandboxPlatformPathError(path)


def is_marker_member(name: str, *, target: str, root: str) -> bool:
    """Whether the member ``name`` of a runtime's own tar of the directory ``target`` is the marker."""
    return posixpath.normpath(posixpath.join(target, name)) == marker_path(root)


def entries_without_marker(entries: list[SandboxDirEntry], *, target: str, root: str) -> list[SandboxDirEntry]:
    """A listing of the directory ``target`` without the marker's entry."""
    if target != root:
        return entries
    return [entry for entry in entries if entry.name != SESSION_MARKER_NAME]
