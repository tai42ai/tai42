"""Every call the source of the shipped packages makes, read without importing it."""

from __future__ import annotations

import ast
import functools
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from _whole_repo_checks.dotted_names import dotted_name, imported_names, last_name
from _whole_repo_checks.shipped import FIRST_PARTY, ShippedPackage, shipped_packages

# A function of the source, plain or async.
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class SourceModule:
    """One parsed module. ``imported`` maps each name an import binds, at any depth, to its dotted name."""

    package: str
    name: str
    path: Path
    tree: ast.Module
    imported: dict[str, str]

    def dotted(self, node: ast.expr) -> str:
        """``node`` as a dotted name, its first name replaced by what it was imported as."""
        return dotted_name(node, self.imported)

    def reads_an_import(self, node: ast.expr) -> bool:
        """Whether the first name of the dotted ``node`` is one an import binds."""
        while isinstance(node, ast.Attribute):
            node = node.value
        return isinstance(node, ast.Name) and node.id in self.imported

    def reads_a_library(self, node: ast.expr) -> bool:
        """Whether the first name of the dotted ``node`` is imported from outside the shipped packages."""
        return self.reads_an_import(node) and not self.dotted(node).startswith((FIRST_PARTY, "."))


@dataclass(frozen=True)
class SourcePlace:
    """Where source stands. ``function`` is the qualified name of the function or class it stands in, empty for none.

    ``around`` holds the module and every function around it, the innermost last.
    """

    module: SourceModule
    function: str
    around: tuple[ast.AST, ...]

    @property
    def scope(self) -> ast.AST:
        """The innermost function around it, or the module."""
        return self.around[-1]

    def function_around(self, depth: int) -> str:
        """The qualified name of the function at ``depth`` of ``around``."""
        parts = self.function.split(".")
        end = 0
        functions = [node for node in self.around[: depth + 1] if isinstance(node, FunctionNode)]
        for function in functions:
            end = parts.index(function.name, end) + 1
        return ".".join(parts[:end])

    @property
    def owner(self) -> str:
        """The qualified name of the class whose method it stands in, empty outside one."""
        return self.function_around(1).rpartition(".")[0]

    @property
    def door(self) -> str:
        """The dotted name of the function, or of the module outside any."""
        return f"{self.module.name}.{self.function}" if self.function else self.module.name


@dataclass(frozen=True)
class SourceFunction(SourcePlace):
    """One definition of a function. It stands in itself: ``function`` is its name, ``around`` ends with ``node``."""

    node: FunctionNode
    is_method: bool

    @property
    def name(self) -> str:
        """Its dotted name."""
        return self.door


@dataclass(frozen=True)
class SourceCall(SourcePlace):
    """One call."""

    node: ast.Call

    @property
    def name(self) -> str:
        """The last part of the called name."""
        return last_name(self.module.dotted(self.node.func))

    @property
    def receiver(self) -> str:
        """What the called name is read from, empty for a plain name."""
        return self.module.dotted(self.node.func).rpartition(".")[0]

    @property
    def place(self) -> str:
        """Where it stands, as ``path:line``."""
        return f"{self.module.path}:{self.node.lineno}"

    @property
    def used(self) -> list[ast.expr]:
        """What it calls, then what it hands over for another to call or read."""
        return [self.node.func, *self.node.args, *(keyword.value for keyword in self.node.keywords)]

    def methods(self, names: Collection[str]) -> list[ast.Attribute]:
        """The methods of ``names`` it calls, or hands over for another to call."""
        return [node for node in self.used if isinstance(node, ast.Attribute) and node.attr in names]


def product_packages(root: Path) -> list[ShippedPackage]:
    """The shipped packages but the end-to-end suite's, whose servers stand in for outside services."""
    return [package for package in shipped_packages(root) if package.member.parts[0] != "e2e"]


def source_modules(root: Path, packages: Iterable[ShippedPackage]) -> list[SourceModule]:
    """Every module of ``packages``, parsed; raises :class:`ValueError` when there is none."""
    modules: list[SourceModule] = []
    for package in packages:
        for name, path in package.modules.items():
            tree = ast.parse((root / path).read_text(encoding="utf-8"), filename=str(path))
            modules.append(SourceModule(package.name, name, path, tree, imported_names(tree)))
    if not modules:
        raise ValueError(f"no module to read under {root}")
    return modules


def _calls_and_functions_in(place: SourcePlace, node: ast.AST, is_class: bool) -> Iterator[SourceCall | SourceFunction]:
    """Every call and every function in ``node``, which stands at ``place``, a class where ``is_class`` says so."""
    module, function, around = place.module, place.function, place.around
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.Call):
            yield SourceCall(module, function, around, child)
        if not isinstance(child, FunctionNode | ast.ClassDef):
            yield from _calls_and_functions_in(place, child, is_class)
            continue
        inner = f"{function}.{child.name}" if function else child.name
        if isinstance(child, ast.ClassDef):
            yield from _calls_and_functions_in(SourcePlace(module, inner, around), child, True)
            continue
        # A decorator and a default are called where the function is defined, not in it.
        defaults = [*child.args.defaults, *(default for default in child.args.kw_defaults if default is not None)]
        outside = ast.Module([ast.Expr(value) for value in [*child.decorator_list, *defaults]], [])
        yield from _calls_and_functions_in(place, outside, False)
        defined = SourceFunction(module, inner, (*around, child), child, is_class)
        yield defined
        yield from _calls_and_functions_in(defined, ast.Module(child.body, []), False)


def _calls_and_functions(modules: Iterable[SourceModule]) -> Iterator[SourceCall | SourceFunction]:
    for module in modules:
        yield from _calls_and_functions_in(SourcePlace(module, "", (module.tree,)), module.tree, False)


def source_functions(modules: Iterable[SourceModule]) -> Iterator[SourceFunction]:
    """Every function ``modules`` define."""
    return (found for found in _calls_and_functions(modules) if isinstance(found, SourceFunction))


def source_calls(modules: Iterable[SourceModule]) -> list[SourceCall]:
    """Every call of ``modules``, in source order."""
    return [found for found in _calls_and_functions(modules) if isinstance(found, SourceCall)]


@functools.cache
def product_modules(root: Path) -> tuple[SourceModule, ...]:
    """Every module of the product packages of the tree at ``root``, read once in a process."""
    return tuple(source_modules(root, product_packages(root)))


@functools.cache
def product_calls(root: Path) -> tuple[SourceCall, ...]:
    """Every call of :func:`product_modules`, read once in a process."""
    return tuple(source_calls(product_modules(root)))


def names_used(module: SourceModule, nodes: Sequence[ast.AST]) -> set[str]:
    """The last part of every name used in ``nodes``, and in each function of ``module`` they name, followed through."""
    functions: dict[str, list[ast.AST]] = {}
    for node in ast.walk(module.tree):
        if isinstance(node, FunctionNode):
            functions.setdefault(node.name, []).append(node)
    used: set[str] = set()
    pending = list(nodes)
    while pending:
        for node in ast.walk(pending.pop()):
            if isinstance(node, ast.Name | ast.Attribute):
                name = last_name(module.dotted(node))
                if name not in used:
                    used.add(name)
                    pending += functions.get(name, [])
    return used
