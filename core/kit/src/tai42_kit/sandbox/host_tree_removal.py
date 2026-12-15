"""The removal of a host directory tree a sandbox's processes wrote.

A session's process may leave a directory its owner cannot write, read or search (a module cache's read-only
directories, a ``chmod a-w``). The provider owns what its sessions made, so such a directory is given back to its
owner and the removal goes on. No link is followed, so nothing outside the tree changes.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path


def remove_host_tree(path: str | Path, *, dir_fd: int | None = None) -> None:
    """Remove the directory tree ``path``, relative to ``dir_fd`` where one is given, whatever its directories' modes.

    Raises as :func:`shutil.rmtree` does: :class:`FileNotFoundError` where ``path`` is gone, another
    :class:`OSError` where an entry cannot be removed or a directory's mode cannot be changed.
    """
    try:
        shutil.rmtree(path, dir_fd=dir_fd)
    except PermissionError:
        # A directory closed to its owner stops the first pass; the second runs over the tree opened to its owner.
        _open_to_owner(os.fspath(path), dir_fd)
        shutil.rmtree(path, dir_fd=dir_fd)


def _open_to_owner(name: str, dir_fd: int | None) -> None:
    """Give the owner read, write and search on the directory ``name`` and on every directory under it.

    The walk keeps its own stack, as :func:`shutil.rmtree` does, so a tree's depth meets no recursion limit. An
    entry gone meanwhile is passed over.
    """
    top = _opened_to_owner(name, dir_fd)
    if top is None:
        return
    stack = [top]
    try:
        while stack:
            directory_fd, subdirectories = stack[-1]
            subdirectory = next(subdirectories, None)
            if subdirectory is None:
                os.close(stack.pop()[0])
                continue
            opened = _opened_to_owner(subdirectory, directory_fd)
            if opened is not None:
                stack.append(opened)
    finally:
        for directory_fd, _ in stack:
            os.close(directory_fd)


def _opened_to_owner(name: str, dir_fd: int | None) -> tuple[int, Iterator[str]] | None:
    """Give the owner read, write and search on the directory ``name``, open it, and name its subdirectories.

    ``None`` where ``name`` is no directory or is gone.
    """
    try:
        mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        if not stat.S_ISDIR(mode):
            return None
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            os.chmod(name, stat.S_IMODE(mode) | stat.S_IRWXU, dir_fd=dir_fd, follow_symlinks=False)
        directory_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    try:
        with os.scandir(directory_fd) as entries:
            subdirectories = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
    except BaseException:
        os.close(directory_fd)
        raise
    return directory_fd, iter(subdirectories)
