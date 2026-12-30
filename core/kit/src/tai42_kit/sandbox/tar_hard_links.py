"""A directory put's hard links, each rewritten as a copy of the member it names.

A hard link becomes a copy, under the link's own name, of the last file, symbolic link or fifo before it that its
target names; any other hard link is refused. Every other byte of the members and of what stands between them passes
through as it is. The rewritten stream is counted against the put's bound as it grows, each part before it is held.
"""

from __future__ import annotations

import io
import tarfile
from typing import IO, cast

from tai42_contract.sandbox import SandboxPutFileBoundError, SandboxRefusedError

from tai42_kit.sandbox.tar_members import unpacked_name
from tai42_kit.sandbox.tar_stream import END_BLOCK


def hard_links_as_copies(members: list[tarfile.TarInfo], tar_stream: bytes, *, limit: int) -> bytes:
    """``tar_stream``, whose entries are ``members``, with each hard link a copy of the member it names.

    ``tar_stream`` itself where it holds no hard link. A hard link whose target names no file, symbolic link or fifo
    among the members before it raises :class:`SandboxRefusedError`; a rewritten stream past ``limit`` bytes raises
    :class:`SandboxPutFileBoundError` before what passes it is read.
    """
    if not any(member.islnk() for member in members):
        return tar_stream
    rewritten = _BoundedStream(limit)
    # What a hard link to each name copies, by the name as it is unpacked.
    sources: dict[str, tarfile.TarInfo] = {}
    passed = 0
    with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
        for member in archive:
            end = archive.offset
            source = member
            if member.islnk():
                linked = sources.get(unpacked_name(member.linkname))
                if linked is None:
                    raise SandboxRefusedError(
                        f"tar member {member.name} is a hard link to {member.linkname}, "
                        "which no file, link or fifo of the tar before it lays"
                    )
                source = linked
                rewritten.append(tar_stream[passed : member.offset])
                _append_copy(rewritten, archive, member, source)
            else:
                rewritten.append(tar_stream[passed:end])
            if source.isreg() or source.issym() or source.isfifo():
                sources[unpacked_name(member.name)] = source
            passed = end
    rewritten.append(END_BLOCK * 2)
    return rewritten.whole()


def _append_copy(
    rewritten: _BoundedStream, archive: tarfile.TarFile, link: tarfile.TarInfo, source: tarfile.TarInfo
) -> None:
    """Append ``archive``'s member ``source`` as an entry of ``link``'s name, mode, owner and time."""
    copy = tarfile.TarInfo(link.name)
    copy.mode, copy.mtime = link.mode, link.mtime
    copy.uid, copy.gid, copy.uname, copy.gname = link.uid, link.gid, link.uname, link.gname
    copy.type, copy.size, copy.linkname = source.type, source.size, source.linkname
    rewritten.append(copy.tobuf(tarfile.PAX_FORMAT, archive.encoding or tarfile.ENCODING, archive.errors))
    if not source.isreg():
        return
    # A sparse member states a size its blocks do not hold, and may state one below zero.
    padded_size = -(-max(source.size, 0) // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
    rewritten.count(padded_size)
    body = cast("IO[bytes]", archive.extractfile(source))
    rewritten.hold(body.read().ljust(padded_size, tarfile.NUL))


class _BoundedStream:
    """A stream built in pieces, its size counted against ``limit`` before each piece is held."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._size = 0
        self._stream = io.BytesIO()

    def count(self, size: int) -> None:
        """Count ``size`` bytes to come; past the limit the put is refused."""
        self._size += size
        if self._size > self._limit:
            raise SandboxPutFileBoundError(self._size, self._limit)

    def hold(self, piece: bytes) -> None:
        """Hold ``piece``, already counted."""
        self._stream.write(piece)

    def append(self, piece: bytes) -> None:
        """Count ``piece``, then hold it."""
        self.count(len(piece))
        self.hold(piece)

    def whole(self) -> bytes:
        return self._stream.getvalue()
