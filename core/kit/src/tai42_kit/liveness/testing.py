"""A liveness file at a path a test chooses, so no test reads or writes the default one."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tai42_kit.liveness.settings import backend_liveness_settings

__all__ = ["liveness_file_at"]

_PATH_VARIABLE = "TAI_BACKEND_LIVENESS_PATH"


@contextmanager
def liveness_file_at(path: Path) -> Iterator[Path]:
    """Point the liveness settings at ``path`` for the block, read fresh inside it and after it."""
    kept = os.environ.get(_PATH_VARIABLE)
    os.environ[_PATH_VARIABLE] = str(path)
    backend_liveness_settings.cache_clear()
    try:
        yield path
    finally:
        if kept is None:
            del os.environ[_PATH_VARIABLE]
        else:
            os.environ[_PATH_VARIABLE] = kept
        backend_liveness_settings.cache_clear()
