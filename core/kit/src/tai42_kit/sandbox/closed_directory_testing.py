"""A directory left closed to its owner's writes, as a session's processes may leave one in a tree they wrote."""

from __future__ import annotations

from pathlib import Path

__all__ = ["make_unwritable_directory"]


def make_unwritable_directory(directory: Path) -> None:
    """Make ``directory`` with its missing parents and a file ``f`` in it, then take its owner's write away."""
    directory.mkdir(parents=True)
    (directory / "f").write_text("x")
    directory.chmod(0o555)
