"""The text of a step on a file that failed: ``<type>: <message> at <path>``."""

from __future__ import annotations

import os


def failure_at(error: BaseException, path: str | os.PathLike[str]) -> str:
    """The failure's type, its message and the path it met.

    An ``OSError``'s message names a path object by its ``repr``: the step that failed is handed a ``str``.
    """
    return f"{type(error).__name__}: {error} at {os.fspath(path)}"
