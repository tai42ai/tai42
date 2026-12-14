"""The replacement of a file whole: at every moment its name holds the earlier content or the new one."""

from __future__ import annotations

import os
from pathlib import Path


def replace_file(path: Path, content: bytes, *, sibling_suffix: str, mode: int) -> None:
    """Give ``path`` this content and mode, the file there or not; on the disk when the call returns.

    The content is written to a sibling first, ``path``'s name with ``sibling_suffix``, which a write that
    fails or is killed may leave and the next one discards. One process at a time replaces a file.

    Raises:
        OSError: before the rename ``path`` is as it was; after it, its directory could not be synced.
    """
    sibling = path.with_name(f"{path.name}{sibling_suffix}")
    # One left there may have a mode that refuses this write.
    sibling.unlink(missing_ok=True)
    with open(os.open(sibling, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(content)
        file.flush()
        os.fchmod(file.fileno(), mode)
        # On the disk before the rename, or a lost machine could leave the name on an empty file.
        os.fsync(file.fileno())
    sibling.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
