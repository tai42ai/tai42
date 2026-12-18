"""The plugin scaffolds a non-plugin member ships as package data: their descriptors and pyprojects.

A scaffold is a plugin a plugin author starts from. It is no workspace member and carries no pin of
its own, so every first-party range it holds follows the GLOBAL derived range.
"""

from __future__ import annotations

from pathlib import Path


def _scaffold_files(members: list[Path], root: Path, name: str) -> list[Path]:
    """Every file called *name* a NON-plugin member ships inside its packaged ``src/`` tree."""
    files: list[Path] = []
    for member in members:
        if member.relative_to(root).parts[0] == "plugins":
            continue
        files.extend(sorted((member / "src").rglob(name)))
    return files


def scaffold_descriptor_files(members: list[Path], root: Path) -> list[Path]:
    """Every scaffold ``tai-plugin.yml``; one that declares no ``contract:`` has nothing to keep current."""
    return _scaffold_files(members, root, "tai-plugin.yml")


def scaffold_pyproject_files(members: list[Path], root: Path) -> list[Path]:
    """Every scaffold ``pyproject.toml``: its first-party requirement ranges are kept as a member's are."""
    return _scaffold_files(members, root, "pyproject.toml")
