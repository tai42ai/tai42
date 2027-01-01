"""Finds code nothing uses: in every Python file, and in every directory that has a ``package.json``.

A script that stands under no ``package.json`` is not judged, since the tool that reads the web packages needs one.

A use in a test counts as a use, and a test module is not judged: its fixtures, stubs and handlers are called by the
test framework. Not judged either, as its caller does not name it: what a registering decorator binds, and a name of
``_CALLED_BY_NAME``. Nor is a member of a class with a base from outside the tree, straight or through its bases: most
are fields and overrides that base's library reads or calls, and the source does not tell those from a method of the
class's own.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vulture import Vulture
from vulture.core import Item
from vulture.utils import ExitCode

from _whole_repo_checks.allow_list import Violation
from _whole_repo_checks.check import Check
from _whole_repo_checks.dotted_names import dotted_name, imported_names
from _whole_repo_checks.node_tools import NODE_TOOLS, run_node_tool
from _whole_repo_checks.registered import REGISTERED_BY
from _whole_repo_checks.shipped import tracked_files
from check_file_size import is_test_file

# The lowest confidence Vulture gives, so nothing it finds is dropped.
MIN_CONFIDENCE = 60

_CALLED_BY_NAME = ["pytest_*", "__getattr__", "__dir__"]

# A base that gives its class no caller of its own.
_NEUTRAL_BASES = {"object", "typing.Protocol", "typing.Generic", "abc.ABC"}


@dataclass
class _Classes:
    """What the judged modules say about classes, read from their source."""

    in_tree: set[str]
    # Per class name, the dotted name of each base; two classes of one name share their bases.
    bases: dict[str, set[str]] = field(default_factory=dict)
    # Per file and line, the class a member at that line belongs to.
    owners: dict[tuple[Path, int], str] = field(default_factory=dict)

    def read(self, path: Path, tree: ast.Module) -> None:
        imported = imported_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                self.bases.setdefault(node.name, set()).update(dotted_name(base, imported) for base in node.bases)
                self.owners |= {(path, line): node.name for line in _member_lines(node)}

    def has_outside_base(self, name: str, seen: frozenset[str] = frozenset()) -> bool:
        """Whether the class ``name`` of the tree has a base from outside it, straight or through its bases."""
        return any(self._is_outside(base, seen | {name}) for base in self.bases[name])

    def _is_outside(self, base: str, seen: frozenset[str]) -> bool:
        top, _, name = base.rpartition(".")
        if base in _NEUTRAL_BASES or name in seen:
            return False
        # A relative import opens with a dot: it names a class of the tree.
        outside = bool(top) and not base.startswith(".") and top.partition(".")[0] not in self.in_tree
        if name not in self.bases or outside:
            return True
        return self.has_outside_base(name, seen)


def _member_lines(node: ast.ClassDef) -> Iterator[int]:
    """The lines a member of the class may be defined at, leaving out what stands inside a method or a class."""
    for statement in node.body:
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            first = min([statement.lineno, *(decorator.lineno for decorator in statement.decorator_list)])
            yield from range(first, statement.lineno + 1)
        else:
            yield from range(statement.lineno, (statement.end_lineno or statement.lineno) + 1)


def _names_in_casts(tree: ast.Module) -> Iterator[str]:
    """Each name inside the quoted type of a ``cast("<type>", value)``, which Vulture does not read as a use."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "cast"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            yield from re.findall(r"\w+", str(node.args[0].value))


def _top_level_names(files: list[Path]) -> set[str]:
    """The top-level import names of the tree: what stands right under a ``src`` or ``scripts`` directory."""
    return {
        Path(path.parts[index + 1]).stem
        for path in files
        for index, part in enumerate(path.parts[:-1])
        if part in ("src", "scripts")
    }


def _unused(root: Path, files: list[Path]) -> list[Item]:
    # Vulture ends the whole process on a path that is not there.
    if missing := [str(path) for path in files if not (root / path).exists()]:
        raise FileNotFoundError(f"tracked by git and missing from disk: {', '.join(missing)}")
    # Vulture passes over an import marked ``noqa: F401``: those it would report are made for what they register.
    vulture = Vulture(ignore_names=_CALLED_BY_NAME, ignore_decorators=REGISTERED_BY)
    vulture.scavenge([root / path for path in files])
    if vulture.exit_code is not ExitCode.NoDeadCode:
        raise ValueError(f"vulture could not read every file under {root}: {vulture.exit_code.name}")
    return vulture.get_unused_code(min_confidence=MIN_CONFIDENCE)


def python_dead_code(root: Path) -> list[Violation]:
    """Every function, class, member and variable outside the tests that no Python file uses.

    Vulture reports no variable whose name opens with one underscore, the mark of a value left unused on purpose, so a
    private constant nothing uses is not found.

    Raises :class:`ValueError` for a file that does not parse or a tree with no Python file, and
    :class:`FileNotFoundError` for a tracked file missing from disk.
    """
    files = tracked_files(root, "*.py")
    if not files:
        raise ValueError(f"no Python file found under {root}")
    unused = _unused(root, files)
    classes = _Classes(_top_level_names(files))
    used_in_casts: set[str] = set()
    for path in files:
        if not is_test_file(path):
            tree = ast.parse((root / path).read_text(encoding="utf-8"), str(path))
            classes.read(path, tree)
            used_in_casts.update(_names_in_casts(tree))
    violations: list[Violation] = []
    for item in unused:
        path = item.filename.relative_to(root.resolve())
        owner = classes.owners.get((path, item.first_lineno))
        called_from_outside = owner is not None and classes.has_outside_base(owner)
        if not is_test_file(path) and item.name not in used_in_casts and not called_from_outside:
            violations.append(
                Violation(
                    f"python {path}: {item.typ} {item.name}",
                    f"{path}:{item.first_lineno}",
                    f"nothing uses the {item.typ} {item.name}",
                )
            )
    return violations


def _package_issues(root: Path, package: Path) -> list[dict[str, Any]]:
    """What ``package`` does not use, read with its own configuration, named by its directory with ``-`` for ``/``."""
    config = NODE_TOOLS / "knip" / f"{'-'.join(package.parts)}.json"
    if not config.exists():
        raise FileNotFoundError(f"{package} has a package.json and no configuration {config.name} in {config.parent}")
    output = run_node_tool(
        "knip",
        f"--directory={root / package}",
        f"--config={config}",
        # Knip's other kinds judge a package's dependencies and how its modules load, or a member of an enum or a
        # namespace, which no package declares.
        "--include=files,exports,types,duplicates",
        "--no-suppressions",
        "--reporter=json",
        # Only a pattern of the configuration that matches no file fails the run; what is unused is in the report.
        "--treat-config-hints-as-errors",
        f"--max-issues={sys.maxsize}",
        cwd=root,
    )
    return json.loads(output)["issues"]


def typescript_dead_code(root: Path) -> list[Violation]:
    """Every file, export and type of a ``package.json`` package that nothing in the package uses."""
    packages = [path.parent for path in tracked_files(root, "*package.json")]
    if not packages:
        raise ValueError(f"no package.json found under {root}")
    violations: list[Violation] = []
    for package in packages:
        for issue in _package_issues(root, package):
            path = package / issue["file"]
            found = [("file", path.name, 1)] if issue["files"] else []
            found += [("export", unused["name"], unused["line"]) for unused in issue["exports"]]
            found += [("type", unused["name"], unused["line"]) for unused in issue["types"]]
            found += [
                ("duplicate export", " and ".join(sorted(name["name"] for name in names)), names[0]["line"])
                for names in issue["duplicates"]
            ]
            violations += [
                Violation(
                    f"typescript {path}: {kind} {name}",
                    f"{path}:{line}",
                    f"nothing in {package} uses the {kind} {name}",
                )
                for kind, name, line in found
            ]
    return violations


def find_dead_code(root: Path) -> list[Violation]:
    """Everything the Python files and the web packages hold outside the tests that nothing uses."""
    return python_dead_code(root) + typescript_dead_code(root)


CHECK = Check(
    "dead-code",
    find_dead_code,
    "Remove what nothing uses. Where another library or program uses it, allow its key with who does.",
)
