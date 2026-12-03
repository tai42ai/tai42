"""How a host provider answers the kit about a workspace directory's entries and moves its regular files.

An entry's answer is the host's ``lstat`` of the path, a link's target its own text. A transfer moves regular files
alone, at the path the kit resolved. The path is opened without blocking and its kind read on the open descriptor,
so a FIFO, a device or a socket is refused at once and no thread waits on it; the blocking part runs off the loop.
"""

from __future__ import annotations

import asyncio
import errno
import os
import stat
from pathlib import Path

from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError, SandboxIsADirectoryError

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
    """Write ``data`` to the regular file at the host ``path``.

    Its missing directories are made; a path that is no regular file, or cannot be one, raises the base
    :class:`SandboxError` naming ``path``.
    """
    try:
        await asyncio.to_thread(_write_regular_file, path, data)
    except OSError as exc:
        # A FIFO with no reader, or a socket, refuses a non-blocking writer's open.
        if exc.errno == errno.ENXIO:
            raise _not_a_regular_file(path) from exc
        raise SandboxError(f"sandbox put_file failed for {path!r}: {exc}") from exc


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


def _write_regular_file(path: str, data: bytes) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK | os.O_CLOEXEC, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _not_a_regular_file(path)
        os.ftruncate(fd, 0)
        with open(fd, "wb", closefd=False) as file:
            file.write(data)
    finally:
        os.close(fd)


def _not_a_regular_file(path: str) -> SandboxError:
    return SandboxError(f"sandbox path {path!r} is not a regular file")
