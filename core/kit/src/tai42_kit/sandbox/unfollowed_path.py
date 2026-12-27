"""A host path opened one component at a time, no symbolic link on it followed.

For a path the kit resolved, so none of its components was a link: one that is a link now was put there since, by what
runs in the workspace, and fails the open as a component that is no directory. What is opened is then acted on by its
descriptor, which stays the directory it was whatever is put at its name.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterator

# A step needs no permission to read a directory it only passes through.
_STEP = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@contextlib.contextmanager
def unfollowed_directory(
    path: str, *, base: int | None = None, make: Callable[[str, int], None] | None = None
) -> Iterator[int]:
    """The directory at the absolute ``path``, or at ``path`` under the open directory ``base``.

    It is open until the block ends, by a descriptor to act beneath, not to read.

    ``make``, where given, is called with the name of each missing component and the descriptor of its directory, to
    make it there.
    """
    directory = os.open("/", _STEP) if base is None else os.dup(base)
    try:
        for name in path.split("/"):
            if name in ("", "."):
                continue
            step = _opened_step(name, directory, make)
            os.close(directory)
            directory = step
        yield directory
    finally:
        os.close(directory)


def _opened_step(name: str, directory: int, make: Callable[[str, int], None] | None) -> int:
    try:
        return os.open(name, _STEP, dir_fd=directory)
    except FileNotFoundError:
        if make is None:
            raise
    make(name, directory)
    return os.open(name, _STEP, dir_fd=directory)


@contextlib.contextmanager
def unfollowed_entry(path: str, *, make: Callable[[str, int], None] | None = None) -> Iterator[tuple[int, str]]:
    """The open directory of the absolute ``path``'s last component, and that component's name, itself not opened."""
    directory_path, name = os.path.split(path.rstrip("/"))
    with unfollowed_directory(directory_path, make=make) as directory:
        yield directory, name or "."


def descriptor_path(descriptor: int, name: str = "") -> str:
    """A path that leads to what ``descriptor`` holds open, or to ``name`` in it, by the descriptor and no other name.

    For an act that takes a path alone.
    """
    return os.path.join(f"/proc/self/fd/{descriptor}", name) if name else f"/proc/self/fd/{descriptor}"
