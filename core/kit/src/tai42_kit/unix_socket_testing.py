"""A directory to bind unix sockets in from a test, within the ``sun_path`` limit on any host."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

__all__ = ["unix_socket_dir_at"]


@contextlib.contextmanager
def unix_socket_dir_at(directory: Path) -> Iterator[Path]:
    """``directory`` as a CWD-relative path to bind unix sockets in, the CWD in it for the block.

    An absolute path under a long temp directory passes the ~107-byte ``sun_path``
    limit; a name relative to the CWD stays within it on any host.
    """
    with contextlib.chdir(directory):
        yield Path()
