"""How a host provider answers the kit about a workspace directory's entries and moves its files and directories.

Every host path is one the kit resolved, no link on it, and each act opens it component by component following none
(:mod:`~tai42_kit.sandbox.unfollowed_path`): a link put in the path's place since is refused, and what it points at
neither read nor written.

An entry's answer is the host's ``lstat`` of the path, a link's target its own text. A file transfer moves regular
files alone. A read opens the path without blocking and reads its kind on the open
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
import secrets
import stat
import tarfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from tai42_contract.sandbox import SandboxDirEntry, SandboxError, SandboxFileNotFoundError, SandboxIsADirectoryError

from tai42_kit.sandbox.dir_listing import dir_entry_kind
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.tar_members import walk_member_landing
from tai42_kit.sandbox.unfollowed_path import descriptor_path, unfollowed_directory, unfollowed_entry


def stat_host_path(path: str) -> PathEntry | None:
    """The entry at the host ``path``, its last component not followed; ``None`` where nothing is there.

    Any other host failure raises the base :class:`SandboxError`: one that is no "no such entry" is never nothing.
    """
    try:
        with unfollowed_entry(path) as (directory, name):
            mode = os.lstat(name, dir_fd=directory).st_mode
            if stat.S_ISLNK(mode):
                return PathEntry("symlink", os.readlink(name, dir_fd=directory))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SandboxError(f"sandbox stat of {path!r} failed: {exc}") from exc
    if stat.S_ISDIR(mode):
        return PathEntry("directory", None)
    if stat.S_ISREG(mode):
        return PathEntry("file", None)
    return PathEntry("other", None)


# What a file is opened to be read with: no link followed, and no wait on a FIFO's writer.
_READ_WITHOUT_WAITING = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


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
    """Write ``data`` to the regular file at the host ``path``.

    Its missing directories are made; a path that is no regular file, a link among them, or cannot be one, raises the
    base :class:`SandboxError` naming ``path``. The write lands by a new entry in the file's directory, so a directory
    that takes none (no write permission on it, another user's file in a sticky directory, a file that is a mount point)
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
    with unfollowed_entry(path) as (directory, name):
        fd = os.open(name, _READ_WITHOUT_WAITING, dir_fd=directory)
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


class _AbandonedError(Exception):
    """The caller of a put is gone: nothing of it lands any more."""


class _Landing:
    """What a put lays at a name of the workspace, step by step, until its caller's cancel abandons it.

    One lock decides which comes first, the cancel or a step. It is held for one step at most, a rename or the making
    or marking of one directory, so the loop's cancel waits on no transfer.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._abandoned = False

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True

    def step(self, act: Callable[[], None]) -> None:
        """Do ``act``, unless the put was abandoned, which raises :class:`_AbandonedError`."""
        with self._lock:
            if self._abandoned:
                raise _AbandonedError
            act()

    def make_directory(self, name: str, directory: int, *, mode: int = 0o777) -> None:
        """Make the directory ``name`` in the open ``directory``; one that stands stays."""

        def make() -> None:
            try:
                os.mkdir(name, mode, dir_fd=directory)
            except FileExistsError:
                if not stat.S_ISDIR(os.lstat(name, dir_fd=directory).st_mode):
                    raise

        self.step(make)

    def replace(self, written: str, name: str, directory: int) -> None:
        """Rename ``written`` over ``name``, both in the open ``directory``."""
        self.step(lambda: os.replace(written, name, src_dir_fd=directory, dst_dir_fd=directory))


def _write_regular_file(path: str, data: bytes, landing: _Landing) -> None:
    try:
        with unfollowed_entry(path, make=landing.make_directory) as (directory, name):
            mode = _regular_file_mode(name, directory, named=path)
            written = _name_beside()
            fd = os.open(written, _NEW_FILE, 0o666, dir_fd=directory)
            try:
                try:
                    if mode is not None:
                        os.fchmod(fd, mode)
                    with open(fd, "wb", closefd=False) as file:
                        file.write(data)
                finally:
                    os.close(fd)
                landing.replace(written, name, directory)
            except BaseException:
                os.unlink(written, dir_fd=directory)
                raise
    except _AbandonedError:
        return


def _regular_file_mode(name: str, directory: int, *, named: str) -> int | None:
    """The permission bits of the regular file ``name`` in the open ``directory``.

    ``None`` where nothing is there; anything else is refused as the path ``named``.
    """
    try:
        mode = os.lstat(name, dir_fd=directory).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), named)
    if not stat.S_ISREG(mode):
        raise _not_a_regular_file(named)
    return stat.S_IMODE(mode)


_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _name_beside() -> str:
    """A short random name for an entry made whole beside the one it is renamed over."""
    return f".put-{secrets.token_hex(8)}"


def _not_a_regular_file(path: str) -> SandboxError:
    return SandboxError(f"sandbox path {path!r} is not a regular file")


def list_host_directory(path: str) -> list[SandboxDirEntry]:
    """Every entry of the host directory ``path``, by name, each read as it is and not followed.

    An entry that went between the directory's read and its own is left out. A name that is no UTF-8 is given with
    the replacement character for each byte that is none. A path that names nothing is
    :class:`SandboxFileNotFoundError`; any other failure the base :class:`SandboxError`.
    """
    try:
        with unfollowed_directory(path) as directory:
            entries = [_listed(name, directory) for name in _names_in(directory)]
    except FileNotFoundError as exc:
        raise SandboxFileNotFoundError(path) from exc
    except OSError as exc:
        raise SandboxError(f"sandbox list_dir failed for {path!r}: {exc}") from exc
    return [entry for entry in entries if entry is not None]


def _names_in(directory: int) -> list[str]:
    """The names in the open ``directory``, sorted."""
    readable = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=directory)
    try:
        return sorted(os.listdir(readable))
    finally:
        os.close(readable)


def _listed(name: str, directory: int) -> SandboxDirEntry | None:
    try:
        found = os.lstat(name, dir_fd=directory)
    except FileNotFoundError:
        return None
    return SandboxDirEntry(
        name=os.fsencode(name).decode("utf-8", "replace"),
        kind=dir_entry_kind(found.st_mode),
        bytes=found.st_size if stat.S_ISREG(found.st_mode) else 0,
        modified_at=datetime.fromtimestamp(found.st_mtime, tz=UTC),
    )


async def pack_host_directory(path: str) -> bytes:
    """The host directory ``path`` as a tar stream of every entry, its members ``.`` and ``./…``."""
    return await asyncio.to_thread(_pack, path)


def _pack(path: str) -> bytes:
    buffer = io.BytesIO()
    try:
        with unfollowed_directory(path) as root, tarfile.open(fileobj=buffer, mode="w") as archive:
            # Each directory is opened from the root as its turn comes, so a deep tree holds no descriptor per level.
            unread = ["."]
            while unread:
                named = unread.pop()
                with unfollowed_directory(named, base=root) as directory:
                    archive.addfile(archive.gettarinfo(descriptor_path(directory, "."), arcname=named))
                    for name in _names_in(directory):
                        if stat.S_ISDIR(os.lstat(name, dir_fd=directory).st_mode):
                            unread.append(f"{named}/{name}")
                        else:
                            _pack_entry(archive, f"{named}/{name}", name, directory)
    except OSError as exc:
        raise SandboxError(f"sandbox get_file(directory=True) failed for {path!r}: {exc}") from exc
    return buffer.getvalue()


def _pack_entry(archive: tarfile.TarFile, member: str, name: str, directory: int) -> None:
    """Add the entry ``name`` of the open ``directory``, no directory, as ``member``."""
    if stat.S_ISREG(os.lstat(name, dir_fd=directory).st_mode):
        with open(os.open(name, _READ_WITHOUT_WAITING, dir_fd=directory), "rb") as file:
            archive.addfile(archive.gettarinfo(arcname=member, fileobj=file), file)
        return
    header = archive.gettarinfo(descriptor_path(directory, name), arcname=member)
    # A tar has no form for a socket.
    if header is not None:
        archive.addfile(header)


async def unpack_into_host_directory(
    path: str, tar_stream: bytes, *, root: str, host_path: Callable[[str], str]
) -> None:
    """Land every member of ``tar_stream`` under the workspace directory ``path``, made where missing, as it is.

    ``path`` and the workspace ``root`` are the session's paths, ``host_path`` the host path of one under ``root``.
    Each member lands where the kit's landing rule puts it, walked in the session's view through what stands as the
    members before it left it: the landing the kit judged. Each keeps its mode and its kind, a link its target as
    given. A member that is no directory takes the place of the file, link or fifo standing at its name; a directory
    there stays. Once the caller is cancelled no further member lands.
    """
    landing = _Landing()
    put = _DirectoryPut(path=path, root=root, host_path=host_path, landing=landing)
    try:
        await asyncio.to_thread(put.unpack, tar_stream)
    except asyncio.CancelledError:
        landing.abandon()
        raise


class _DirectoryPut:
    """A tar unpacked in the session's directory ``path``, each member laid at the host path of its landing."""

    def __init__(self, *, path: str, root: str, host_path: Callable[[str], str], landing: _Landing) -> None:
        self._path = path
        self._root = root
        self._host_path = host_path
        self._landing = landing

    def unpack(self, tar_stream: bytes) -> None:
        path = self._host_path(self._path)
        try:
            # errorlevel 2: a member's mode, time or owner the host refuses raises, where the default logs it.
            with (
                asyncio.Runner() as walks,
                tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:", errorlevel=2) as archive,
                unfollowed_directory(path, make=self._landing.make_directory),
            ):
                self._lay_members(archive, walks)
        except _AbandonedError:
            return
        except (tarfile.TarError, OSError) as exc:
            raise SandboxError(f"sandbox put_file(directory=True) failed for {path!r}: {exc}") from exc

    def _lay_members(self, archive: tarfile.TarFile, walks: asyncio.Runner) -> None:
        directories: dict[str, tarfile.TarInfo] = {}
        for member in archive:
            host_landing = self._host_path(walks.run(self._landing_of(member)))
            if member.isdir():
                with unfollowed_entry(host_landing, make=self._landing.make_directory) as (directory, name):
                    # Its own mode comes last: until then its members are laid in it.
                    self._landing.make_directory(name, directory, mode=0o700)
                directories[host_landing] = member
            else:
                self._lay(archive, member, host_landing)
        # The deepest first, so a mode that closes a directory closes no way to one still to be marked.
        for host_landing in sorted(directories, reverse=True):
            with unfollowed_directory(host_landing) as directory:
                marked = functools.partial(_mark, archive, directories[host_landing], descriptor_path(directory))
                self._landing.step(marked)

    async def _landing_of(self, member: tarfile.TarInfo) -> str:
        landing, _ = await walk_member_landing(
            member.name, directory=member.isdir(), path=self._path, root=self._root, stat=self._stat
        )
        return landing

    async def _stat(self, path: str) -> PathEntry | None:
        return stat_host_path(self._host_path(path))

    def _lay(self, archive: tarfile.TarFile, member: tarfile.TarInfo, host_landing: str) -> None:
        """Make ``member``, no directory, whole beside its landing, then rename it over what stands there."""
        with unfollowed_entry(host_landing, make=self._landing.make_directory) as (directory, name):
            written = _name_beside()
            _make(archive, member, written, directory)
            try:
                if member.issym():
                    archive.chown(member, descriptor_path(directory, written), numeric_owner=False)
                else:
                    made = os.open(written, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
                    try:
                        _mark(archive, member, descriptor_path(made))
                    finally:
                        os.close(made)
                self._landing.replace(written, name, directory)
            except BaseException:
                os.unlink(written, dir_fd=directory)
                raise


def _make(archive: tarfile.TarFile, member: tarfile.TarInfo, name: str, directory: int) -> None:
    """Make ``member``, a link, a fifo or a file, as the new entry ``name`` of the open ``directory``."""
    if member.issym():
        os.symlink(member.linkname, name, dir_fd=directory)
        return
    if member.isfifo():
        os.mkfifo(name, 0o600, dir_fd=directory)
        return
    fd = os.open(name, _NEW_FILE, 0o600, dir_fd=directory)
    try:
        archive.makefile(member, descriptor_path(fd))
    except BaseException:
        os.unlink(name, dir_fd=directory)
        raise
    finally:
        os.close(fd)


def _mark(archive: tarfile.TarFile, member: tarfile.TarInfo, path: str) -> None:
    """Give what is at ``path`` the owner, the mode and the time of ``member``."""
    archive.chown(member, path, numeric_owner=False)
    archive.chmod(member, path)
    archive.utime(member, path)
