"""A local directory as a tar stream rooted at its content, and such a stream unpacked into a local directory.

Both ways run in constant memory: no member is kept once it is passed on or written, whatever the directory holds.
"""

from __future__ import annotations

import io
import os
import tarfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

#: The most bytes of a local file read at once, and the least a tar's chunk holds but its last.
CHUNK_BYTES = 64 * 1024

_END = tarfile.NUL * (2 * tarfile.BLOCKSIZE)


def tar_chunks(folder: Path) -> Iterator[bytes]:
    """``folder`` as a tar rooted at its content, read as the chunks are taken.

    Every name of a hard-linked file is a file of its own. An entry that cannot be read, that a tar cannot hold, or
    that shrinks while it is read raises :class:`OSError`.
    """
    pending = bytearray()
    for piece in _entry_pieces(folder, ""):
        pending += piece
        if len(pending) >= CHUNK_BYTES:
            yield bytes(pending)
            pending.clear()
    yield bytes(pending) + _END


def _entry_pieces(folder: str | Path, prefix: str) -> Iterator[bytes]:
    with os.scandir(folder) as entries:
        for entry in entries:
            # An archive keeps every inode it has met, to name a file's second name as a link: one per entry keeps none.
            archive = tarfile.TarFile(fileobj=io.BytesIO(), mode="w")
            member = archive.gettarinfo(entry.path, f"{prefix}{entry.name}")
            if member is None:
                raise OSError(f"{entry.path} is neither a file, a directory, a link, a fifo nor a device")
            yield member.tobuf()
            if member.isreg():
                yield from _file_pieces(entry.path, member.size)
            elif member.isdir():
                yield from _entry_pieces(entry.path, f"{member.name}/")


def _file_pieces(path: str, size: int) -> Iterator[bytes]:
    """The first ``size`` bytes of the file at ``path``, filled up to a whole block."""
    left = size
    with open(path, "rb") as file:
        while left > 0:
            piece = file.read(min(left, CHUNK_BYTES))
            if not piece:
                raise OSError(f"{path} shrank while it was read")
            left -= len(piece)
            yield piece
    yield tarfile.NUL * (-size % tarfile.BLOCKSIZE)


class _ChunkReader:
    """Chunks of at most :data:`tarfile.RECORDSIZE` bytes as the file a tar stream is read from."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks

    def read(self, _size: int, /) -> bytes:
        return next(self._chunks, b"")


def unpack_tar(chunks: Iterator[bytes], destination: Path) -> None:
    """Unpack the tar stream ``chunks``, each of at most :data:`tarfile.RECORDSIZE` bytes, into ``destination``.

    An entry standing at a member's path is replaced, a directory kept; the rest is left. A member the ``data``
    filter refuses, or a hard link to a file that is not there, raises :class:`tarfile.TarError`, the members before
    it standing.
    """
    # The directories the last member lies in: each gets its modified time back once its last member is written.
    entered: list[tarfile.TarInfo] = []
    # ``stream`` is what keeps no member; the type stubs lack it, and ask of a stream's file more than its ``read``.
    with tarfile.open(  # pyright: ignore[reportCallIssue]
        fileobj=_ChunkReader(chunks), mode="r|", bufsize=tarfile.RECORDSIZE, stream=True
    ) as archive:
        for member in archive:
            while entered and not PurePosixPath(member.name).is_relative_to(entered[-1].name):
                archive.extract(entered.pop(), destination, filter=_replacing_data_filter)
            archive.extract(member, destination, filter=_replacing_data_filter)
            if member.isdir():
                entered.append(member)
        while entered:
            archive.extract(entered.pop(), destination, filter=_replacing_data_filter)


def _replacing_data_filter(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    """:func:`tarfile.data_filter`, the entry ``member`` replaces removed where the filter takes it."""
    if member.islnk() and not os.path.exists(os.path.join(destination, member.linkname)):
        raise tarfile.ReadError(f"{member.name!r} is a hard link to {member.linkname!r}, which is not there")
    standing = _standing_entry(member.name, destination)
    if standing is None:
        return tarfile.data_filter(member, destination)
    # The filter judges a name through the link standing at it; the member lands in the link's place.
    link_target = os.readlink(standing) if standing.is_symlink() else None
    if link_target is not None:
        standing.unlink()
    try:
        taken = tarfile.data_filter(member, destination)
    except tarfile.FilterError:
        if link_target is not None:
            standing.symlink_to(link_target)
        raise
    standing.unlink(missing_ok=True)
    return taken


def _standing_entry(name: str, destination: str) -> Path | None:
    """What stands at the member ``name`` inside ``destination`` and is no directory; a link there is not followed."""
    name = name.strip("/")
    if not os.path.lexists(os.path.join(destination, name)):
        return None
    folder, last = os.path.split(name)
    parent = Path(os.path.realpath(os.path.join(destination, folder)))
    standing = parent / last
    if not parent.is_relative_to(os.path.realpath(destination)) or (standing.is_dir() and not standing.is_symlink()):
        return None
    return standing


__all__ = ["CHUNK_BYTES", "tar_chunks", "unpack_tar"]
