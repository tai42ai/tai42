"""A directory transfer's tar members: where each lands before a put is unpacked, and a stream passed on without some.

Every path is the runtime's own, absolute; the paths of a tar are its members' names, taken from the directory the
tar is unpacked in.
"""

from __future__ import annotations

import asyncio
import io
import posixpath
import sys
import tarfile
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Iterable

from tai42_contract.sandbox import (
    SandboxError,
    SandboxPathOutsideWorkspaceError,
    SandboxRefusedError,
    SandboxTarMemberOutsideWorkspaceError,
)

from tai42_kit.sandbox.path_walk import PathStat, walk_workspace_path
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.session_marker import check_not_marker
from tai42_kit.sandbox.tar_stream import END_BLOCK

_CARRIED_TYPES = frozenset({tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.FIFOTYPE})
_REFUSED_TYPE_NAMES = {
    tarfile.CHRTYPE: "a character device",
    tarfile.BLKTYPE: "a block device",
}

_DIRECTORY = PathEntry("directory", None)
_FILE = PathEntry("file", None)
_OTHER = PathEntry("other", None)

# The headers that stand before a member's own and say more of it: its long names, its pax records.
_EXTENDING_TYPES = frozenset(
    {tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE, tarfile.SOLARIS_XHDTYPE}
)

# What a header is read with in place of the data after it, of which tarfile reads a pax sparse file's map alone.
_NO_SPARSE_MAP = b"0\n".ljust(tarfile.BLOCKSIZE, tarfile.NUL)


async def check_tar_members(
    members: Iterable[tarfile.TarInfo], *, path: str, root: str, stat: PathStat
) -> dict[str, tarfile.TarInfo]:
    """Refuse a tar that, unpacked in the resolved directory ``path``, writes outside ``root`` or at the marker.

    The answer is, by the absolute path each lands at, the last member of the tar landing there.

    Each member is judged where it lands: its name walked from ``path`` through ``stat``'s answers and what the
    members before it lay. A member that is no directory lands in place of the file, link or fifo standing at its name,
    a link there not followed; a file or fifo lands on a directory standing there; a symbolic link named where a
    directory stands raises :class:`SandboxRefusedError`. A symbolic link is carried whatever it points at, since what
    goes through it is judged. A member that is no directory, regular file, symbolic link or fifo raises
    :class:`SandboxRefusedError`. A member landing outside or named by an absolute path raises
    :class:`SandboxTarMemberOutsideWorkspaceError`; one landing at the marker,
    :class:`~tai42_contract.sandbox.SandboxPlatformPathError`. Past those, a symbolic link inside ``root`` whose name
    ends in ``.`` or ``..``, and a member under something that is no directory, raise :class:`SandboxRefusedError`.
    The members are a whole tar's, so a refusal comes before any is unpacked.
    """
    landings = _Landings(path=path, root=root, stat=stat)
    for member in members:
        # A tar holds many members: the loop's other work runs between two.
        await asyncio.sleep(0)
        if member.type not in _CARRIED_TYPES:
            kind = _REFUSED_TYPE_NAMES.get(member.type, f"of type {member.type!r}")
            raise SandboxRefusedError(f"tar member {member.name} is {kind}, which a directory put does not carry")
        try:
            await landings.check(member)
        except SandboxPathOutsideWorkspaceError as outside:
            raise SandboxTarMemberOutsideWorkspaceError(member.name) from outside
    return landings.landed


def unpacked_name(name: str) -> str:
    """A tar's ``name`` as the unpackers read it: each ``..`` taken out with the component before it, a link or not."""
    return posixpath.normpath(name.lstrip("/"))


async def walk_member_landing(
    name: str, *, directory: bool, path: str, root: str, stat: PathStat
) -> tuple[str, str | None]:
    """Where a tar member named ``name``, unpacked in ``path``, lands, and the deepest directory that exists on the way.

    Its name is read by :func:`unpacked_name`, then walked through ``stat``'s answers. A ``directory`` member is walked
    whole. Any other lands at its own last component in its walked directory, in place of what stands there: a link
    there is not followed. A directory standing there is the deepest existing one, kept for the members after it.
    Under something that is no directory there is no such directory: ``None``.
    """
    # A name ending in "", "." or ".." names a directory, reached through every component, as a directory member is.
    names_a_directory = posixpath.basename(name.rstrip("/")) in ("", ".", "..")
    name = unpacked_name(name)
    if directory or names_a_directory:
        walked = await walk_workspace_path(posixpath.join(path, name), root=root, stat=stat)
        return walked.path, walked.existing_directory
    head, last = posixpath.split(name)
    walked_head = await walk_workspace_path(posixpath.join(path, head), root=root, stat=stat)
    landing = posixpath.join(walked_head.path, last)
    if walked_head.entry is not None and walked_head.entry.kind != "directory":
        return landing, None
    if walked_head.existing_directory != walked_head.path:
        return landing, walked_head.existing_directory
    standing = await stat(landing)
    if standing is not None and standing.kind == "directory":
        return landing, landing
    return landing, walked_head.path


class _Landings:
    """Where a tar's members land in ``path``, read in the tar's order.

    ``_entries`` holds what is at each path: the runtime's answer, asked once, under what the tar's members lay.
    ``_made`` holds the directories the tar makes, where the runtime has nothing. ``landed`` holds the last member
    that landed at each path.
    """

    def __init__(self, *, path: str, root: str, stat: PathStat) -> None:
        self._path = path
        self._root = root
        self._runtime_stat = stat
        self._entries: dict[str, PathEntry | None] = {}
        self._made: set[str] = set()
        self.landed: dict[str, tarfile.TarInfo] = {}

    async def check(self, member: tarfile.TarInfo) -> None:
        """Refuse ``member`` by where it lands, or keep what it lays for the members after it."""
        landing, existing_directory = await walk_member_landing(
            member.name, directory=member.isdir(), path=self._path, root=self._root, stat=self._stat
        )
        check_not_marker(landing, root=self._root, path=member.name)
        if member.name.startswith("/"):
            raise SandboxTarMemberOutsideWorkspaceError(member.name)
        if member.issym() and posixpath.basename(member.name.rstrip("/")) in ("", ".", ".."):
            # Such a name is a directory's own: an unpack lays no link there, or replaces the directory.
            raise SandboxRefusedError(
                f"tar member {member.name} is a link with no name of its own, which no unpack lays"
            )
        if member.issym() and landing == existing_directory:
            # The unpackers differ there: one drops the link, one replaces the directory, one fails the put.
            raise SandboxRefusedError(
                f"tar member {member.name} is a link named where a directory stands, which a directory put does not lay"
            )
        if existing_directory is None:
            raise SandboxRefusedError(f"tar member {member.name} lies under a file")
        self._lay(landing, _laid_entry(member), existing_directory=existing_directory)
        self.landed[landing] = member

    async def _stat(self, path: str) -> PathEntry | None:
        if path not in self._entries:
            in_made = posixpath.dirname(path) in self._made
            self._entries[path] = None if in_made else await self._runtime_stat(path)
        return self._entries[path]

    def _lay(self, landing: str, entry: PathEntry, *, existing_directory: str) -> None:
        """Keep ``entry`` at ``landing``, the missing directories down to it made, a directory ``entry`` among them.

        A directory already at ``landing`` is kept: where an unpack replaces it, nothing lands under it after.
        """
        if landing == existing_directory:
            return
        made = landing if entry.kind == "directory" else posixpath.dirname(landing)
        while made != existing_directory:
            self._entries[made] = _DIRECTORY
            self._made.add(made)
            made = posixpath.dirname(made)
        self._entries[landing] = entry


def _laid_entry(member: tarfile.TarInfo) -> PathEntry:
    """What the carried ``member`` lays where it lands."""
    if member.issym():
        return PathEntry("symlink", member.linkname)
    if member.isdir():
        return _DIRECTORY
    if member.isfifo():
        return _OTHER
    return _FILE


def filter_tar_members(
    stream: AsyncIterable[bytes], take: Callable[[tarfile.TarInfo], bool]
) -> tuple[AsyncGenerator[bytes], list[tarfile.TarInfo]]:
    """The tar ``stream`` less each member whose header ``take`` accepts, and those members' headers.

    What is passed on is the stream's own bytes, as they come; only a member's headers are held. The headers of the
    members taken are there once the passed-on stream has ended. A stream that is no tar, or ends inside a member,
    raises :class:`SandboxError`; an error of ``stream`` or of ``take`` is raised as it is. ``stream`` stays its
    caller's to close.
    """
    taken: list[tarfile.TarInfo] = []
    return _without_taken(_TarBytes(stream), take, taken), taken


async def _without_taken(
    source: _TarBytes, take: Callable[[tarfile.TarInfo], bool], taken: list[tarfile.TarInfo]
) -> AsyncGenerator[bytes]:
    # The global pax headers read so far: each stands for every member after it.
    shared = b""
    first = await source.exactly(tarfile.BLOCKSIZE)
    while first != END_BLOCK:
        # One chunk holds many members: the loop's other work runs between two.
        await asyncio.sleep(0)
        if _read_header(first).type == tarfile.XGLTYPE:
            header = first + await _data_blocks(source, first)
            shared += header
            yield header
        else:
            header = await _member_header(source, first)
            member, data_size = _read_member(shared, header)
            kept = not take(member)
            if kept:
                yield header
            else:
                taken.append(member)
            while data_size > 0:
                piece = await source.up_to(data_size)
                data_size -= len(piece)
                if kept:
                    yield piece
        if await source.ended():
            return
        first = await source.exactly(tarfile.BLOCKSIZE)
    yield first
    while not await source.ended():
        yield await source.up_to(sys.maxsize)


async def _member_header(source: _TarBytes, first: bytes) -> bytes:
    """Every block before the data of the member whose header begins with the block ``first``."""
    header = block = first
    while _read_header(block).type in _EXTENDING_TYPES:
        header += await _data_blocks(source, block)
        block = await source.exactly(tarfile.BLOCKSIZE)
        header += block
    # A GNU sparse header's flag that another block of its map follows, at its own place in the blocks after it.
    more = _read_header(block).type == tarfile.GNUTYPE_SPARSE and block[482]
    while more:
        block = await source.exactly(tarfile.BLOCKSIZE)
        header += block
        more = block[504]
    return header


async def _data_blocks(source: _TarBytes, block: bytes) -> bytes:
    """The data, in whole blocks, of the extension or global header ``block``."""
    blocks = -(-_read_header(block).size // tarfile.BLOCKSIZE)
    return await source.exactly(blocks * tarfile.BLOCKSIZE)


def _read_header(block: bytes) -> tarfile.TarInfo:
    """The one header ``block``, read without the headers before it."""
    try:
        return tarfile.TarInfo.frombuf(block, tarfile.ENCODING, "surrogateescape")
    except tarfile.TarError as exc:
        raise _no_tar(exc) from exc


def _read_member(shared: bytes, header: bytes) -> tuple[tarfile.TarInfo, int]:
    """The member whose blocks before its data are ``header``, and the size of its data in whole blocks."""
    read = shared + header
    try:
        with tarfile.open(fileobj=io.BytesIO(read + _NO_SPARSE_MAP), mode="r:") as archive:
            member = archive.next()
            if member is None:
                raise tarfile.ReadError("a header with no member")
            return member, archive.offset - len(read)
    except (tarfile.TarError, ValueError) as exc:
        raise _no_tar(exc) from exc


def _no_tar(reason: object) -> SandboxError:
    return SandboxError(f"the directory transfer is not a tar stream: {reason}")


class _TarBytes:
    """A stream of byte chunks read by exact sizes."""

    def __init__(self, stream: AsyncIterable[bytes]) -> None:
        self._chunks = aiter(stream)
        self._chunk = b""
        self._read = 0

    async def ended(self) -> bool:
        """Whether nothing is left, the next chunk taken in where this one is read."""
        while self._read == len(self._chunk):
            try:
                self._chunk = await anext(self._chunks)
            except StopAsyncIteration:
                return True
            self._read = 0
        return False

    async def up_to(self, size: int) -> bytes:
        """The next bytes as they come, at least one and at most ``size``; a stream that has ended raises."""
        if await self.ended():
            raise _no_tar("it is cut short")
        start, self._read = self._read, min(len(self._chunk), self._read + size)
        return self._chunk[start : self._read]

    async def exactly(self, size: int) -> bytes:
        """The next ``size`` bytes whole."""
        pieces: list[bytes] = []
        while size > 0:
            pieces.append(await self.up_to(size))
            size -= len(pieces[-1])
        return b"".join(pieces)
