"""A file that cannot be removed, for every user: a mode refuses nothing to root."""

from __future__ import annotations

import errno
import os
from typing import Any

import pytest


def refuse_to_remove(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Have a removal given the bare ``name``, as one by its directory's descriptor is, fail as the system's does."""
    unlink = os.unlink

    def refuse(path: Any, *, dir_fd: int | None = None) -> None:
        if path == name:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refuse)
