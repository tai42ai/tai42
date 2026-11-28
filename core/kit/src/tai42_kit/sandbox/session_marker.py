"""The platform's marker file kept out of the files verbs, on every provider.

The marker (:data:`~tai42_contract.sandbox.SESSION_MARKER_NAME`) sits at the workspace root. No
files verb serves or writes it: a put or a get at its path, the put's alone or as an entry of a
tar, is refused with :class:`~tai42_contract.sandbox.SandboxPlatformPathError`, and a directory
get of the root carries it not. Paths here are the contained absolute paths the kit session
resolved.
"""

from __future__ import annotations

import io
import posixpath
import tarfile

from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxError, SandboxPlatformPathError


def _marker_path(root: str) -> str:
    return posixpath.join(root, SESSION_MARKER_NAME)


def check_not_marker(target: str, *, root: str, path: str) -> None:
    """Refuse ``path``, resolved to ``target``, where it is the marker's path."""
    if target == _marker_path(root):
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


def _lands_at_marker(member: tarfile.TarInfo, *, target: str, root: str) -> bool:
    return posixpath.normpath(posixpath.join(target, member.name)) == _marker_path(root)


def refuse_marker_entries(tar_stream: bytes, *, target: str, root: str) -> None:
    """Refuse a directory put into ``target`` whose tar holds an entry that lands at the marker."""
    for member in _members(tar_stream, verb="put_file"):
        if _lands_at_marker(member, target=target, root=root):
            raise SandboxPlatformPathError(member.name)


def without_marker(tar_stream: bytes, *, target: str, root: str) -> bytes:
    """A directory get of ``target`` as a tar stream that carries no marker entry."""
    members = _members(tar_stream, verb="get_file")
    if not any(_lands_at_marker(member, target=target, root=root) for member in members):
        return tar_stream
    kept = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as source,
        tarfile.open(fileobj=kept, mode="w") as archive,
    ):
        for member in source.getmembers():
            if _lands_at_marker(member, target=target, root=root):
                continue
            archive.addfile(member, source.extractfile(member) if member.isfile() else None)
    return kept.getvalue()
