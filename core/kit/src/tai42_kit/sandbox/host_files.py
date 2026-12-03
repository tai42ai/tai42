"""How a host provider's file transfer reads and writes a regular file of a workspace directory.

A transfer moves regular files alone. The path is opened without blocking and its kind read on the open descriptor,
so a FIFO, a device or a socket is refused at once and no thread waits on it; the blocking part runs off the loop.
"""

from __future__ import annotations

import asyncio
import errno
import os
import stat
from pathlib import Path

from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError, SandboxIsADirectoryError

from tai42_kit.sandbox.workspace_paths import resolve_host_transfer_path


async def read_host_file(path: str, *, root: str) -> bytes:
    """The bytes of the regular file ``path`` resolves to under the workspace directory ``root``.

    A path that names nothing is :class:`SandboxFileNotFoundError`, a directory :class:`SandboxIsADirectoryError`,
    any other kind and any other failure the base :class:`SandboxError`; each names ``path``.
    """
    resolved = resolve_host_transfer_path(path, root=root)
    try:
        return await asyncio.to_thread(_read_regular_file, resolved, path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise SandboxFileNotFoundError(path) from exc
    except OSError as exc:
        raise SandboxError(f"sandbox get_file failed for {path!r}: {exc}") from exc


async def write_host_file(path: str, data: bytes, *, root: str) -> None:
    """Write ``data`` to the regular file ``path`` resolves to under the workspace directory ``root``.

    Its missing directories are made; a path that is no regular file, or cannot be one, raises the base
    :class:`SandboxError` naming ``path``.
    """
    resolved = resolve_host_transfer_path(path, root=root)
    try:
        await asyncio.to_thread(_write_regular_file, resolved, data, path)
    except OSError as exc:
        # A FIFO with no reader, or a socket, refuses a non-blocking writer's open.
        if exc.errno == errno.ENXIO:
            raise _not_a_regular_file(path) from exc
        raise SandboxError(f"sandbox put_file failed for {path!r}: {exc}") from exc


def _read_regular_file(resolved: str, path: str) -> bytes:
    fd = os.open(resolved, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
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


def _write_regular_file(resolved: str, data: bytes, path: str) -> None:
    Path(resolved).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(resolved, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK | os.O_CLOEXEC, 0o666)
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
