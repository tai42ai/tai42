"""The removal of a host directory tree a sandbox's processes wrote.

A session's process may leave a directory its owner cannot write, read or search (a module cache's read-only
directories, a ``chmod a-w``). The provider owns what its sessions made, so such a directory is given back to its owner
and the removal goes on. A session's process may also leave a tree deeper than the provider's free file descriptors, so
the removal holds no more descriptors open for a deeper tree. No link is followed, so nothing outside the tree
changes.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class _Level:
    """A directory the walk entered: its name in its parent, its identity, and its subdirectories not yet removed."""

    name: str
    identity: tuple[int, int]
    subdirectories: Iterator[str]


def remove_host_tree(path: str | Path, *, dir_fd: int | None = None) -> None:
    """Remove the directory tree ``path``, relative to ``dir_fd`` where one is given, whatever its directories' modes.

    The walk holds at most two descriptors open whatever the tree's depth: a directory and its parent or child as it
    steps between them, or a directory and its listing's own. It climbs back through ``..``, checked to be the
    directory it came down from. An entry gone meanwhile is passed over.

    Raises :class:`FileNotFoundError` where ``path`` is gone, :class:`NotADirectoryError` where it is no directory
    (a link included), another :class:`OSError` where an entry cannot be removed, a directory's mode cannot be
    changed, or a directory of the tree is moved out of it during the walk.
    """
    top = os.fspath(path)
    directory_fd, identity = _entered(top, dir_fd)
    try:
        levels = [_Level(top, identity, _unlink_all_but_subdirectories(directory_fd))]
        while True:
            level = levels[-1]
            subdirectory = next(level.subdirectories, None)
            if subdirectory is not None:
                try:
                    subdirectory_fd, identity = _entered(subdirectory, directory_fd)
                except FileNotFoundError:
                    continue
                parent_fd, directory_fd = directory_fd, subdirectory_fd
                os.close(parent_fd)
                levels.append(_Level(subdirectory, identity, _unlink_all_but_subdirectories(directory_fd)))
                continue
            levels.pop()
            if not levels:
                break
            emptied_fd, directory_fd = directory_fd, _parent(directory_fd, levels[-1].identity)
            os.close(emptied_fd)
            try:
                os.rmdir(level.name, dir_fd=directory_fd)
            except FileNotFoundError:
                continue
    finally:
        os.close(directory_fd)
    os.rmdir(top, dir_fd=dir_fd)


def _entered(name: str, dir_fd: int | None) -> tuple[int, tuple[int, int]]:
    """Give the owner read, write and search on the directory ``name``, open it, and return it with its identity."""
    mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), name)
    if mode & stat.S_IRWXU != stat.S_IRWXU:
        os.chmod(name, stat.S_IMODE(mode) | stat.S_IRWXU, dir_fd=dir_fd, follow_symlinks=False)
    directory_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=dir_fd)
    opened = os.fstat(directory_fd)
    return directory_fd, (opened.st_dev, opened.st_ino)


def _parent(directory_fd: int, identity: tuple[int, int]) -> int:
    """Open the parent of ``directory_fd``, which must be the directory of ``identity``."""
    parent_fd = os.open("..", _DIRECTORY_FLAGS, dir_fd=directory_fd)
    opened = os.fstat(parent_fd)
    if (opened.st_dev, opened.st_ino) != identity:
        os.close(parent_fd)
        raise OSError("a directory of the tree was moved during its removal")
    return parent_fd


def _unlink_all_but_subdirectories(directory_fd: int) -> Iterator[str]:
    """Unlink every entry of ``directory_fd`` that is no directory; return the names of its subdirectories."""
    with os.scandir(directory_fd) as listed:
        entries = list(listed)
    subdirectories = []
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            subdirectories.append(entry.name)
            continue
        try:
            os.unlink(entry.name, dir_fd=directory_fd)
        except FileNotFoundError:
            continue
    return iter(subdirectories)
