"""The platform's marker file kept out of the files verbs, on every provider.

The marker (:data:`~tai42_contract.sandbox.SESSION_MARKER_NAME`) sits at the workspace root. No
files verb serves or writes it: a put or a get at its path, the put's alone or as an entry of a
tar, is refused with :class:`~tai42_contract.sandbox.SandboxPlatformPathError`, and a listing or a
directory get of the root carries it not. Paths here are contained absolute paths. A directory
put's rule is read at the extraction's hook on each entry's landing path; a listing's and a
directory get's on the resolved target, every symbolic link on it followed.
"""

from __future__ import annotations

import io
import os
import posixpath
import tarfile
from collections.abc import Callable

from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxDirEntry, SandboxError, SandboxPlatformPathError

from tai42_kit.sandbox.tar_stream import tar_members


def marker_path(root: str) -> str:
    """The marker's path on the disk whose root is ``root``."""
    return posixpath.join(root, SESSION_MARKER_NAME)


def check_not_marker(target: str, *, root: str, path: str) -> None:
    """Refuse ``path``, resolved to ``target``, where it is the marker's path."""
    if target == marker_path(root):
        raise SandboxPlatformPathError(path)


def _is_marker_entry(member: tarfile.TarInfo, *, target: str, root: str) -> bool:
    """Whether ``member`` of a runtime's own tar of ``target``, named by its real path under it, is the marker."""
    return posixpath.normpath(posixpath.join(target, member.name)) == marker_path(root)


def marker_refusing_filter(root: str) -> Callable[[tarfile.TarInfo, str], tarfile.TarInfo]:
    """Tarfile's ``data`` filter, refusing besides an entry that lands at the platform's marker.

    The ``data`` filter keeps an entry contained, refuses special files and sanitises permissions. An
    entry lands at the marker where the path its write acts at is the marker's, or where it is a hard
    link whose target is. That path is its name as the extraction normalises it, under the destination,
    every link on it followed as the filesystem stands when the entry is reached (a link the workspace
    holds, a link an earlier entry of the same tar made): its own name followed too for an entry written
    through it (a regular file, a hard link, a directory), and not for a symbolic-link entry, which
    replaces what its name holds. The marker's refusal is read before the ``data`` filter's, so an entry
    at the marker is the platform's whatever the ``data`` filter would say of it. The runtime runs it over
    the members before anything lands, then as the extraction's filter. ``root`` and the destination are
    host paths.
    """
    marker = os.path.join(root, SESSION_MARKER_NAME)

    def refuse(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo:
        # An entry lands at its name with the leading separators stripped.
        name = member.name.lstrip("/" + os.sep)
        # And at a path with no trailing separator.
        named = os.path.join(dest_path, name).rstrip("/")
        if member.issym():
            landing = os.path.join(os.path.realpath(os.path.dirname(named)), os.path.basename(named))
        else:
            landing = os.path.realpath(named)
        if landing == marker or (
            member.islnk() and os.path.realpath(os.path.join(dest_path, member.linkname)) == marker
        ):
            raise SandboxPlatformPathError(member.name)
        return tarfile.data_filter(member, dest_path)

    return refuse


def entries_without_marker(entries: list[SandboxDirEntry], *, target: str, root: str) -> list[SandboxDirEntry]:
    """A listing of the directory ``target`` without the marker's entry."""
    if target != root:
        return entries
    return [entry for entry in entries if entry.name != SESSION_MARKER_NAME]


def without_marker(tar_stream: bytes, *, target: str, root: str) -> bytes:
    """A directory get of ``target`` as a tar stream that carries no marker entry."""
    try:
        members = tar_members(tar_stream)
    except tarfile.TarError as exc:
        raise SandboxError(f"get_file: the directory transfer is not a tar stream: {exc}") from exc
    if not any(_is_marker_entry(member, target=target, root=root) for member in members):
        return tar_stream
    kept = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as source,
        tarfile.open(fileobj=kept, mode="w") as archive,
    ):
        for member in source.getmembers():
            if _is_marker_entry(member, target=target, root=root):
                continue
            archive.addfile(member, source.extractfile(member) if member.isfile() else None)
    return kept.getvalue()
