"""How a host provider answers the kit about a workspace directory's entries and moves its files and directories.

An entry's answer is the host's ``lstat`` of the path, a link's target its own text. A file transfer moves regular
files alone, at the path the kit resolved. A read opens the path without blocking and reads its kind on the open
descriptor, and a write reads its kind before writing, so a FIFO, a device or a socket is refused at once and no
thread waits on it; the blocking part runs off the loop. A write lands whole by a new entry in the file's directory
renamed over it, or not at all; a directory that takes no new entry refuses the write. A directory transfer is a tar
stream of every entry as it is, its members named from inside the directory, each member of a put laid where the
session sees its name.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import io
import os
import posixpath
import secrets
import stat
import tarfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from tai42_contract.sandbox import SandboxDirEntry, SandboxError, SandboxFileNotFoundError, SandboxIsADirectoryError

from tai42_kit.sandbox.dir_listing import dir_entry_kind
from tai42_kit.sandbox.path_walk import WalkedPath, walk_workspace_path
from tai42_kit.sandbox.session import PathEntry


def stat_host_path(path: str) -> PathEntry | None:
    """The entry at the host ``path``, its last component not followed; ``None`` where nothing is there.

    Any other host failure raises the base :class:`SandboxError`: one that is no "no such entry" is never nothing.
    """
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode):
            return PathEntry("symlink", os.readlink(path))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SandboxError(f"sandbox stat of {path!r} failed: {exc}") from exc
    if stat.S_ISDIR(mode):
        return PathEntry("directory", None)
    if stat.S_ISREG(mode):
        return PathEntry("file", None)
    return PathEntry("other", None)


async def read_host_file(path: str) -> bytes:
    """The bytes of the regular file at the host ``path``.

    A path that names nothing is :class:`SandboxFileNotFoundError`, a directory :class:`SandboxIsADirectoryError`,
    any other kind and any other failure the base :class:`SandboxError`; each names ``path``.
    """
    try:
        return await asyncio.to_thread(_read_regular_file, path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise SandboxFileNotFoundError(path) from exc
    except OSError as exc:
        raise SandboxError(f"sandbox get_file failed for {path!r}: {exc}") from exc


async def write_host_file(path: str, data: bytes) -> None:
    """Write ``data`` to the regular file at the host ``path``, a link there writing its target.

    Its missing directories are made; a path that is no regular file, or cannot be one, raises the base
    :class:`SandboxError` naming ``path``. The write lands by a new entry in the file's directory, so a directory that
    takes none (no write permission on it, another user's file in a sticky directory, a file that is a mount point)
    raises the base :class:`SandboxError` naming ``path`` and leaves the file as it was. A write whose caller is
    cancelled before it lands never lands: the file is as it was, then and after the write's thread ends.
    """
    landing = _Landing()
    try:
        await asyncio.to_thread(_write_regular_file, path, data, landing)
    except asyncio.CancelledError:
        landing.abandon()
        raise
    except OSError as exc:
        raise SandboxError(f"sandbox put_file failed for {path!r}: {exc.strerror}") from exc


def _read_regular_file(path: str) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            raise SandboxIsADirectoryError(path)
        if not stat.S_ISREG(mode):
            raise _not_a_regular_file(path)
        with open(fd, "rb", closefd=False) as file:
            return file.read()
    finally:
        os.close(fd)


class _Landing:
    """A write's one landing, which its caller's cancel and its rename decide under one lock, whichever comes first.

    The lock is held for a rename at most, so the loop's cancel waits on no write.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._abandoned = False

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True

    def land(self, written: str, path: str) -> bool:
        """Rename ``written`` over ``path``, unless the write was abandoned; whether it landed."""
        with self._lock:
            if self._abandoned:
                return False
            os.replace(written, path)
            return True


def _write_regular_file(path: str, data: bytes, landing: _Landing) -> None:
    target = os.path.realpath(path)
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    mode = _regular_file_mode(target, named=path)
    fd, written = _open_beside(target)
    try:
        try:
            if mode is not None:
                os.fchmod(fd, mode)
            with open(fd, "wb", closefd=False) as file:
                file.write(data)
        finally:
            os.close(fd)
        landed = landing.land(written, target)
    except BaseException:
        os.unlink(written)
        raise
    if not landed:
        os.unlink(written)


def _regular_file_mode(path: str, *, named: str) -> int | None:
    """The permission bits of the regular file at ``path``; ``None`` where nothing is there, anything else refused."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), named)
    if not stat.S_ISREG(mode):
        raise _not_a_regular_file(named)
    return stat.S_IMODE(mode)


def _open_beside(path: str) -> tuple[int, str]:
    """A new file, open for writing, of a short random name in ``path``'s directory: its descriptor and its path."""
    written = os.path.join(os.path.dirname(path), f".put-{secrets.token_hex(8)}")
    return os.open(written, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o666), written


def _not_a_regular_file(path: str) -> SandboxError:
    return SandboxError(f"sandbox path {path!r} is not a regular file")


def list_host_directory(path: str) -> list[SandboxDirEntry]:
    """Every entry of the host directory ``path``, by name, each read as it is and not followed.

    A path that names nothing is :class:`SandboxFileNotFoundError`; any other failure the base :class:`SandboxError`.
    """
    try:
        with os.scandir(path) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
            return [_listed(entry) for entry in entries]
    except FileNotFoundError as exc:
        raise SandboxFileNotFoundError(path) from exc
    except OSError as exc:
        raise SandboxError(f"sandbox list_dir failed for {path!r}: {exc}") from exc


def _listed(entry: os.DirEntry[str]) -> SandboxDirEntry:
    found = entry.stat(follow_symlinks=False)
    return SandboxDirEntry(
        name=entry.name,
        kind=dir_entry_kind(found.st_mode),
        bytes=found.st_size if entry.is_file() else 0,
        modified_at=datetime.fromtimestamp(found.st_mtime, tz=UTC),
    )


async def pack_host_directory(path: str) -> bytes:
    """The host directory ``path`` as a tar stream of every entry, its members ``.`` and ``./…``."""
    return await asyncio.to_thread(_pack, path)


def _pack(path: str) -> bytes:
    buffer = io.BytesIO()
    try:
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            archive.add(path, arcname=".")
    except OSError as exc:
        raise SandboxError(f"sandbox get_file(directory=True) failed for {path!r}: {exc}") from exc
    return buffer.getvalue()


async def unpack_into_host_directory(
    path: str, tar_stream: bytes, *, root: str, host_path: Callable[[str], str]
) -> None:
    """Land every member of ``tar_stream`` under the workspace directory ``path``, made where missing, as it is.

    ``path`` and the workspace ``root`` are the session's paths, ``host_path`` the host path of one under ``root``.
    Each member lands where the session sees its name: walked from ``path`` through what stands, each link followed by
    its text as the session reads it, the last component of a member that is no directory not followed. Each keeps its
    mode and its kind, a link its target as given: the kit judged every member's landing. A member that is no
    directory takes the place of the file, link or fifo standing at its name; a directory there stays.
    """
    landings = _SessionLandings(path=path, root=root, host_path=host_path)
    await asyncio.to_thread(_unpack, host_path(path), tar_stream, landings)


def _unpack(path: str, tar_stream: bytes, landings: _SessionLandings) -> None:
    try:
        with asyncio.Runner() as walks, tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            os.makedirs(path, exist_ok=True)
            laid = functools.partial(landings.laid, walks)
            archive.extractall(path, filter=laid)  # noqa: S202 - every member's landing was judged
    except (tarfile.TarError, OSError) as exc:
        raise SandboxError(f"sandbox put_file(directory=True) failed for {path!r}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class _SessionLandings:
    """Where a member of a tar unpacked in the session's directory ``path`` lands on the host."""

    path: str
    root: str
    host_path: Callable[[str], str]

    def laid(self, walks: asyncio.Runner, member: tarfile.TarInfo, _directory: str) -> tarfile.TarInfo:
        """``member`` named by the host path of its landing, the entry there removed first where both are no directory.

        A hard link's target is named so too. Extraction itself would open a standing fifo or write through a standing
        link for a file, and refuse a fifo over anything that stands.
        """
        landing = walks.run(self._landing(member.name, follow_last=member.isdir()))
        if member.islnk():
            member = member.replace(linkname=walks.run(self._landing(member.linkname, follow_last=False)), deep=False)
        if not member.isdir():
            _remove_what_stands(landing)
        return member.replace(name=landing, deep=False)

    async def _landing(self, name: str, *, follow_last: bool) -> str:
        own = _without_trailing_dots(name)
        head, last = posixpath.split(own)
        if follow_last or last in ("", ".."):
            walked = await self._walk(own)
            return self.host_path(walked.path)
        walked = await self._walk(head)
        return self.host_path(posixpath.join(walked.path, last))

    async def _walk(self, name: str) -> WalkedPath:
        return await walk_workspace_path(posixpath.join(self.path, name), root=self.root, stat=self._stat)

    async def _stat(self, path: str) -> PathEntry | None:
        return stat_host_path(self.host_path(path))


def _without_trailing_dots(name: str) -> str:
    """``name`` less the trailing separators and ``.`` components, which name the same entry."""
    components = name.split("/")
    while components and components[-1] in ("", "."):
        components.pop()
    return "/".join(components)


def _remove_what_stands(landing: str) -> None:
    """Remove the entry at the host path ``landing`` where it is no directory."""
    try:
        standing = os.lstat(landing).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(standing):
        os.unlink(landing)
