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

from tai42_kit.sandbox.path_walk import PathStat, WalkedPath, walk_workspace_path
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.session_marker import check_not_marker
from tai42_kit.sandbox.tar_stream import END_BLOCK

_CARRIED_TYPES = frozenset(
    {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE}
)
_DEVICE_NAMES = {tarfile.CHRTYPE: "a character device", tarfile.BLKTYPE: "a block device"}

_DIRECTORY = PathEntry("directory", None)

# The headers that stand before a member's own and say more of it: its long names, its pax records.
_EXTENDING_TYPES = frozenset(
    {tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE, tarfile.SOLARIS_XHDTYPE}
)

# What a header is read with in place of the data after it, of which tarfile reads a pax sparse file's map alone.
_NO_SPARSE_MAP = b"0\n".ljust(tarfile.BLOCKSIZE, tarfile.NUL)


async def check_tar_members(members: Iterable[tarfile.TarInfo], *, path: str, root: str, stat: PathStat) -> None:
    """Refuse a tar that, unpacked in the resolved directory ``path``, writes outside ``root`` or at the marker.

    Each member is judged where it lands: its name walked from ``path`` through ``stat``'s answers and the links the
    members before it make, the last component of a link's own name not followed. A symbolic link is carried whatever
    it points at, since what goes through it is judged; a hard link's target is walked as a link's own name is.
    A member that is no directory, regular file, link or fifo raises :class:`SandboxRefusedError`. A member landing
    outside, named by an absolute path, or a hard link whose target lies outside raises
    :class:`SandboxTarMemberOutsideWorkspaceError`; one landing at the marker, or a hard link to it,
    :class:`~tai42_contract.sandbox.SandboxPlatformPathError`. Past those, a link inside ``root`` whose name ends in
    ``.`` or ``..``, and a hard link whose target has a ``..`` component or ends in ``.``, ``..`` or ``/``, raise
    :class:`SandboxRefusedError`. The members are a whole tar's, so a refusal comes before any is unpacked.
    """
    landings = _Landings(path=path, root=root, stat=stat)
    for member in members:
        # A tar holds many members: the loop's other work runs between two.
        await asyncio.sleep(0)
        if member.type not in _CARRIED_TYPES:
            kind = _DEVICE_NAMES.get(member.type, f"of type {member.type!r}")
            raise SandboxRefusedError(f"tar member {member.name} is {kind}, which a directory transfer does not carry")
        try:
            await landings.check(member)
        except SandboxPathOutsideWorkspaceError as outside:
            raise SandboxTarMemberOutsideWorkspaceError(member.name) from outside
        if (member.issym() or member.islnk()) and posixpath.basename(member.name.rstrip("/")) in ("", ".", ".."):
            # Such a name is a directory's own: an unpack lays no link there, or replaces the directory.
            raise SandboxRefusedError(
                f"tar member {member.name} is a link with no name of its own, which no unpack lays"
            )
        if member.islnk() and _target_read_apart(member.linkname):
            raise SandboxRefusedError(
                f"tar member {member.name} is a hard link to {member.linkname}, "
                "a target with a parent step or no name of its own"
            )


def _target_read_apart(linkname: str) -> bool:
    """Whether unpacks read the hard-link target ``linkname`` apart.

    The kernel resolves such a target, tarfile's fallback normalises it, GNU tar drops all before its last ``..``.
    """
    parts = linkname.split("/")
    return ".." in parts or parts[-1] in ("", ".")


class _Landings:
    """Where a tar's members land in ``path``, read in the tar's order.

    ``_entries`` holds what is at each path: the runtime's answer, asked once, under what the tar's links change.
    ``_made`` holds the directories a link's landing makes, where the runtime has nothing.
    """

    def __init__(self, *, path: str, root: str, stat: PathStat) -> None:
        self._path = path
        self._root = root
        self._runtime_stat = stat
        self._entries: dict[str, PathEntry | None] = {}
        self._made: set[str] = set()

    async def check(self, member: tarfile.TarInfo) -> None:
        """Refuse ``member`` by where it lands, or keep the link it makes for the members after it."""
        name = member.name.lstrip("/")
        link = PathEntry("symlink", member.linkname) if member.issym() else None
        if member.islnk():
            target, link = await self._hard_link_target(member.linkname)
            check_not_marker(target, root=self._root, path=member.name)
        if link is not None:
            directory, landing = await self._own_path(name)
        else:
            directory, landing = None, (await self._walk(name)).path
        check_not_marker(landing, root=self._root, path=member.name)
        if member.name.startswith("/"):
            raise SandboxTarMemberOutsideWorkspaceError(member.name)
        if link is not None and directory is not None:
            self._lay_link(landing, link, directory=directory)

    async def _hard_link_target(self, linkname: str) -> tuple[str, PathEntry | None]:
        """What a hard link to ``linkname`` links, and its entry where that is a symbolic link: the link itself."""
        directory, target = await self._own_path(linkname)
        if directory.entry is None or directory.entry.kind != "directory":
            return target, None
        found = await self._stat(target)
        return target, found if found is not None and found.kind == "symlink" else None

    async def _own_path(self, name: str) -> tuple[WalkedPath, str]:
        """``name``'s directory walked, and the path of ``name``'s own last component in it, not followed."""
        head, last = posixpath.split(name.rstrip("/"))
        if last in ("", ".", ".."):
            # The name is a directory's, reached through every component, with none of its own to keep.
            walked = await self._walk(name)
            return walked, walked.path
        walked = await self._walk(head)
        return walked, posixpath.join(walked.path, last)

    async def _walk(self, name: str) -> WalkedPath:
        return await walk_workspace_path(posixpath.join(self._path, name), root=self._root, stat=self._stat)

    async def _stat(self, path: str) -> PathEntry | None:
        if path not in self._entries:
            in_made = posixpath.dirname(path) in self._made
            self._entries[path] = None if in_made else await self._runtime_stat(path)
        return self._entries[path]

    def _lay_link(self, landing: str, link: PathEntry, *, directory: WalkedPath) -> None:
        """Keep ``link`` at ``landing``, the missing directories above it made."""
        made = directory.path
        while directory.existing_directory is not None and made != directory.existing_directory:
            self._entries[made] = _DIRECTORY
            self._made.add(made)
            made = posixpath.dirname(made)
        self._entries[landing] = link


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
