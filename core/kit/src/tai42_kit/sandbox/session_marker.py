"""The platform's marker file kept out of the files verbs, on every provider.

The marker (:data:`~tai42_contract.sandbox.SESSION_MARKER_NAME`) sits at the workspace root. No
files verb serves or writes it: a put or a get at its path, the put's alone or as an entry of a
tar, is refused with :class:`~tai42_contract.sandbox.SandboxPlatformPathError`, and a listing or a
directory get of the root carries it not. Paths here are contained absolute paths. A directory
put's rule is read at the extraction's hook on each entry's landing path; a listing's and a
directory get's on the target the provider's runtime resolved, every symbolic link on it followed,
the runtime applying them after its resolution. A directory put's stream is read as a tar before
any runtime unpacks it.
"""

from __future__ import annotations

import io
import os
import posixpath
import tarfile
from collections.abc import Callable

from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxDirEntry, SandboxError, SandboxPlatformPathError


def _marker_path(root: str) -> str:
    return posixpath.join(root, SESSION_MARKER_NAME)


def check_not_marker(target: str, *, root: str, path: str) -> None:
    """Refuse ``path``, resolved to ``target``, where it is the marker's path."""
    if target == _marker_path(root):
        raise SandboxPlatformPathError(path)


def check_not_marker_through_link(resolved: str, *, named: str, root: str, path: str) -> None:
    """Refuse ``path`` where the symbolic links on it resolve it to the marker's path.

    ``named`` is the normalised path before any link is followed. A path that names the marker itself
    passes: it is the runtime's own write of the marker, the files verbs having refused it before.
    """
    if resolved == _marker_path(root) and named != resolved:
        raise SandboxPlatformPathError(path)


def _members(tar_stream: bytes, *, verb: str) -> list[tarfile.TarInfo]:
    if not tar_stream:
        # An empty stream carries no entry.
        return []
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            return archive.getmembers()
    except tarfile.TarError as exc:
        raise SandboxError(f"{verb}: the directory transfer is not a tar stream: {exc}") from exc


def check_tar_stream(tar_stream: bytes) -> None:
    """Refuse, with :class:`~tai42_contract.sandbox.SandboxError`, a directory put's ``tar_stream`` that is no tar."""
    _members(tar_stream, verb="put_file")


def _is_marker_entry(member: tarfile.TarInfo, *, target: str, root: str) -> bool:
    """Whether ``member`` of a runtime's own tar of ``target``, named by its real path under it, is the marker."""
    return posixpath.normpath(posixpath.join(target, member.name)) == _marker_path(root)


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
    members = _members(tar_stream, verb="get_file")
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
