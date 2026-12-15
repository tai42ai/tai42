"""The removal of a host directory tree a sandbox's processes wrote.

A session's process may leave a directory its owner cannot write, read or search (a module cache's read-only
directories, a ``chmod a-w``). The provider owns what its sessions made, so such a directory is given back to its
owner and the removal goes on. No link is followed, so nothing outside the tree changes.
"""

from __future__ import annotations

import os
import shutil
import stat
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

    An entry gone meanwhile is passed over.
    """
    try:
        mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        if not stat.S_ISDIR(mode):
            return
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            os.chmod(name, stat.S_IMODE(mode) | stat.S_IRWXU, dir_fd=dir_fd, follow_symlinks=False)
        directory_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    try:
        with os.scandir(directory_fd) as entries:
            subdirectories = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
        for subdirectory in subdirectories:
            _open_to_owner(subdirectory, directory_fd)
    finally:
        os.close(directory_fd)
