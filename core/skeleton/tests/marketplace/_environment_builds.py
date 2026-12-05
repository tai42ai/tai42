"""The builds an environment directory holds."""

from __future__ import annotations

from pathlib import Path


def build_ids(root: Path) -> list[str]:
    """The build ids under ``root``'s ``builds`` directory, sorted; none when it has no such directory."""
    builds = root / "builds"
    return sorted(entry.name for entry in builds.iterdir()) if builds.is_dir() else []
