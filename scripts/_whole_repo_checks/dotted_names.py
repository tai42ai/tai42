"""What the names of one module stand for: the dotted name each import binds, and an expression as a dotted name."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from importlib.util import resolve_name
from pathlib import Path


def imported_names(tree: ast.Module) -> dict[str, str]:
    """Each name an import of ``tree`` binds, at any depth, with its dotted name; a relative one opens with its dots."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = "." * node.level + (node.module or "")
            joint = "" if source.endswith(".") else "."
            names.update({alias.asname or alias.name: f"{source}{joint}{alias.name}" for alias in node.names})
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                names[alias.asname or top] = alias.name if alias.asname else top
    return names


def imported_modules(tree: ast.Module) -> set[str]:
    """The dotted name of each module the ``import`` statements of ``tree`` import, its parent packages among them.

    What a ``from`` import binds is a module only where one stands under that name, which ``tree`` does not say.
    """
    return {
        ".".join(parts[: end + 1])
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for parts in [alias.name.split(".") for alias in node.names]
        for end in range(len(parts))
    }


def absolute_name(dotted: str, module: str, path: Path) -> str:
    """``dotted``, as ``module`` at ``path`` imports it, its leading dots replaced by the package they climb to.

    Raises :class:`ValueError` where they climb past the top package.
    """
    try:
        return resolve_name(dotted, module if path.name == "__init__.py" else module.rpartition(".")[0])
    except ImportError as error:
        raise ValueError(f"{path}: the import {dotted} leads out of its package") from error


def dotted_name(node: ast.expr, imported: Mapping[str, str]) -> str:
    """``node`` as a dotted name, its first name replaced by what ``imported`` says it was imported as.

    A call in it reads ``()``, a subscript is left out, and what is no name reads ``?``.
    """
    match node:
        case ast.Name():
            return imported.get(node.id, node.id)
        case ast.Attribute():
            return f"{dotted_name(node.value, imported)}.{node.attr}"
        case ast.Call():
            return f"{dotted_name(node.func, imported)}()"
        case ast.Subscript():
            return dotted_name(node.value, imported)
        case _:
            return "?"


def enclosing_names(dotted: str) -> Iterator[str]:
    """The name ``dotted``, then each name it stands under, the nearest first."""
    while dotted:
        yield dotted
        dotted = dotted.rpartition(".")[0]


def last_name(dotted: str) -> str:
    """The last part of a dotted name."""
    return dotted.rpartition(".")[2]
