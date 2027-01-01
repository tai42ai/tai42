"""What the repository ships: the Python packages of the workspace members, and the web packages."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from _range_sync.members import discover_members
from check_file_size import tracked_python_files

# How the name of every import package of the workspace opens.
FIRST_PARTY = "tai42_"

# Where the web channel's build writes its bundles, beside that plugin's Python source. The checks leave them out: they
# read the sources a bundle is built from.
BUNDLES = Path("plugins/channel-web/src")


@dataclass(frozen=True)
class ShippedPackage:
    """A top-level import package of a workspace member.

    ``member`` is the member's repo-relative directory. ``modules`` maps the dotted name of every tracked module,
    those in a directory without an ``__init__.py`` included, to its repo-relative file.
    """

    name: str
    member: Path
    modules: dict[str, Path]


def tracked_files(root: Path, *patterns: str) -> list[Path]:
    """The repo-relative path of every git-tracked file under ``root`` that matches one of ``patterns``."""
    output = subprocess.run(  # noqa: S603 fixed argv, no shell
        ["git", "ls-files", "-z", "--", *patterns],  # noqa: S607 fixed, trusted executable resolved from PATH
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [Path(entry) for entry in output.split("\0") if entry]


def web_files(root: Path) -> list[Path]:
    """Every tracked TypeScript and JavaScript file under ``root`` but the built bundles."""
    files = tracked_files(root, "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs")
    return [path for path in files if not path.is_relative_to(BUNDLES)]


def web_packages(root: Path) -> dict[Path, Path]:
    """Each of :func:`web_files` with the directory of its package.

    That is the nearest directory above it with a ``package.json``. A file under none belongs to the repository's own
    unit, ``.``, which is installed and built as no package is.
    """
    manifests = {path.parent for path in tracked_files(root, "*package.json") if path.name == "package.json"}
    return {path: next((up for up in path.parents if up in manifests), Path(".")) for path in web_files(root)}


def _module_name(path: Path) -> str:
    parts = path.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def shipped_packages(root: Path) -> list[ShippedPackage]:
    """Every import package under a workspace member's ``src``, by member and name.

    Raises :class:`FileNotFoundError` for a workspace with no member, or a member with no tracked module.
    """
    members = [member.relative_to(root) for member in discover_members(root)]
    if not members:
        raise FileNotFoundError(f"no workspace member found under {root}")
    tracked = [path.relative_to(root) for path in tracked_python_files(root)]
    packages: list[ShippedPackage] = []
    for member in members:
        source = member / "src"
        modules: dict[str, dict[str, Path]] = {}
        for path in sorted(tracked):
            if path.is_relative_to(source):
                inside = path.relative_to(source)
                modules.setdefault(inside.parts[0], {})[_module_name(inside)] = path
        if not modules:
            raise FileNotFoundError(f"the workspace member {member} has no tracked module under {source}")
        packages += [ShippedPackage(name, member, modules[name]) for name in sorted(modules)]
    return packages
