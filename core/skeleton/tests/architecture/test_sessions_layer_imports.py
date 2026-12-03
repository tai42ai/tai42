"""The sessions package's imports: nothing of the sessions operation, and every one at its module's top.

The operation's doors build on the package, never the reverse; every import counts, a function-local one
included.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import tai42_skeleton

_SKELETON_SRC = Path(tai42_skeleton.__file__).parent
_LAYER = _SKELETON_SRC / "sessions"
_OPERATION = "tai42_skeleton.operations.sessions"

_Import = ast.Import | ast.ImportFrom


def _layer_imports() -> Iterator[tuple[str, ast.Module, _Import]]:
    """Every import under the package: its module's path, the module's tree and the import's node."""
    for path in sorted(_LAYER.rglob("*.py")):
        rel = path.relative_to(_SKELETON_SRC).as_posix()
        module = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(module):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                yield rel, module, node


def _imported_modules(node: _Import) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if node.module is None:
        return []
    return [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]


def _operation_imports() -> list[str]:
    return [
        f"{rel}:{node.lineno}"
        for rel, _module, node in _layer_imports()
        if any(module == _OPERATION or module.startswith(f"{_OPERATION}.") for module in _imported_modules(node))
    ]


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _module_top_imports(module: ast.Module) -> set[int]:
    """The ids of the imports in the module's body or in its module-level ``if TYPE_CHECKING:`` blocks."""
    top: set[int] = set()
    for statement in module.body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            top.add(id(statement))
        elif isinstance(statement, ast.If) and _is_type_checking(statement.test):
            top.update(id(inner) for inner in statement.body if isinstance(inner, (ast.Import, ast.ImportFrom)))
    return top


def _imports_below_the_module_top() -> list[str]:
    tops: dict[str, set[int]] = {}
    sites: list[str] = []
    for rel, module, node in _layer_imports():
        top = tops.setdefault(rel, _module_top_imports(module))
        if id(node) not in top:
            sites.append(f"{rel}:{node.lineno}")
    return sites


def test_the_sessions_package_imports_nothing_of_the_sessions_operation() -> None:
    assert _operation_imports() == []


def test_every_import_of_the_sessions_package_stands_at_its_module_top() -> None:
    """A call-time import hides a cycle: the package's import graph stands in its module tops."""
    assert _imports_below_the_module_top() == []


def test_the_guard_sees_the_layer() -> None:
    # The walk reads real modules: an empty layer would pass the guard vacuously.
    assert (_LAYER / "actor" / "holder.py").is_file()
