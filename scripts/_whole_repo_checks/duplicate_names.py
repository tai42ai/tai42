"""Finds one public name that two packages define: a Python name, a TypeScript export, a settings key, a route.

A Python name is public where a module binds it at its top level and it opens with no underscore. What a registering
decorator binds is left out: its caller is the registry, by a name the registry gives it. A re-export defines nothing:
an import, or an assignment whose whole value is the same name read straight off a module, ``Name = module.Name``. A
module is what an ``import`` statement imports or a source file of a package; any other imported name is an object, and
the same name read off it defines its name.

Each package that defines the name is a violation with a key of its own: while two still define it, a package that
joins or leaves changes no other's.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tai42_kit.settings import registered_settings

from _whole_repo_checks.allow_list import Violation
from _whole_repo_checks.check import Check
from _whole_repo_checks.dotted_names import absolute_name, imported_modules, imported_names, last_name
from _whole_repo_checks.node_tools import run_node_script
from _whole_repo_checks.offline_app import import_shipped_modules, in_new_process, offline_app
from _whole_repo_checks.plugin_routes import declared_routes
from _whole_repo_checks.registered import is_registered
from _whole_repo_checks.shipped import ShippedPackage, shipped_packages, web_packages

_SKELETON = Path("core/skeleton")

# What each module or program names alike on purpose: its own logger, and the function its command starts.
_ONE_EACH = {"logger", "main"}


@dataclass(frozen=True)
class Definition:
    """One definition of a public name: the package directory it is in and the place it stands at.

    ``extends`` holds the packages whose class of the same name the definition is a class of: that class with more to
    it, not a second one.
    """

    kind: str
    name: str
    package: Path
    place: str
    extends: frozenset[Path] = frozenset()


def _top_level(statements: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Every statement of a module body, those under its ``if``, ``try`` and ``with`` blocks included."""
    for statement in statements:
        yield statement
        if isinstance(statement, ast.If | ast.Try | ast.With):
            for field in ("body", "orelse", "finalbody"):
                yield from _top_level(getattr(statement, field, []))
            for handler in getattr(statement, "handlers", []):
                yield from _top_level(handler.body)


def _defined_names(node: ast.stmt) -> list[str]:
    """The names ``node`` binds: a function, a class, a type, or each plain name an assignment gives its value."""
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    if isinstance(node, ast.TypeAlias):
        return [node.name.id]
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        targets = [node.target]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _re_exported_name(node: ast.stmt, names: dict[str, str], modules: set[str]) -> str | None:
    """The name an assignment reads straight off a module, one of the dotted names ``modules``."""
    if not isinstance(node, ast.Assign | ast.AnnAssign) or not isinstance(node.value, ast.Attribute):
        return None
    first, dot, rest = ast.unparse(node.value.value).partition(".")
    if first in names and f"{names[first]}{dot}{rest}" in modules:
        return node.value.attr
    return None


def _extended_packages(node: ast.stmt, names: dict[str, str], member_of: dict[str, Path]) -> frozenset[Path]:
    """The packages of the bases of its own name that the class ``node`` has."""
    if not isinstance(node, ast.ClassDef):
        return frozenset()
    # A base with its type arguments, ``Base[int]``, is the class ``Base``.
    bases = [ast.unparse(base.value if isinstance(base, ast.Subscript) else base) for base in node.bases]
    dotted = [names.get(first, first) + dot + rest for first, dot, rest in (base.partition(".") for base in bases)]
    return frozenset(
        member_of[top]
        for base in dotted
        if last_name(base) == node.name and (top := base.partition(".")[0]) in member_of
    )


def python_definitions(root: Path, packages: list[ShippedPackage]) -> list[Definition]:
    """Every public top-level function, class, type and value of ``packages``."""
    member_of = {package.name: package.member for package in packages}
    source_modules = {module for package in packages for module in package.modules}
    definitions: list[Definition] = []
    for package in packages:
        for module, path in package.modules.items():
            tree = ast.parse((root / path).read_text(encoding="utf-8"), str(path))
            top_level = list(_top_level(tree.body))
            imports = ast.Module([node for node in top_level if isinstance(node, ast.Import | ast.ImportFrom)], [])
            names = {bound: absolute_name(name, module, path) for bound, name in imported_names(imports).items()}
            modules = source_modules | imported_modules(imports)
            for node, name in [(statement, name) for statement in top_level for name in _defined_names(statement)]:
                if name.startswith("_") or name in _ONE_EACH or is_registered(node):
                    continue
                if name == _re_exported_name(node, names, modules):
                    continue
                extends = _extended_packages(node, names, member_of) - {package.member}
                definitions.append(Definition("name", name, package.member, f"{path}:{node.lineno}", extends))
    return definitions


def typescript_definitions(root: Path) -> list[Definition]:
    """Every name a TypeScript or JavaScript file outside the tests defines and exports."""
    packages = web_packages(root)
    # What a test file exports is no public name of its package.
    files = [path for path in packages if not re.search(r"\.(test|spec)\.", path.name)]
    found = json.loads(run_node_script("exported-names.mjs", *map(str, files), cwd=root))
    return [
        Definition(
            "export",
            export["name"],
            packages[path],
            f"{path}:{export['line']}",
        )
        for path in files
        for export in found[str(path)]
    ]


def setting_definitions(packages: list[ShippedPackage]) -> list[Definition]:
    """Every environment name a settings class of ``packages`` reads; imports every module of theirs."""
    with offline_app():
        import_shipped_modules(packages)
    modules = {module: (package.member, path) for package in packages for module, path in package.modules.items()}
    # A settings class of no module here comes from a library: it is no package's definition.
    return [
        Definition("setting", name, modules[info.module][0], f"{modules[info.module][1]} ({info.name})")
        for info in registered_settings()
        if info.module in modules
        for field in info.fields
        for name in field.accepted_env_vars
    ]


def _route_definition(method: str, path: str, package: Path, place: Path) -> Definition:
    # The name of a path parameter is no part of what the route answers.
    return Definition("route", f"{method} {re.sub(r'{[^}]*}', '{}', path)}", package, str(place))


def plugin_route_definitions(root: Path, packages: list[ShippedPackage]) -> list[Definition]:
    """Every route the descriptor a package ships declares."""
    return [
        _route_definition(method, route.path, package.member, route.file)
        for package in packages
        for route in declared_routes(root, package)
        for method in route.row.methods
    ]


def skeleton_route_definitions() -> list[Definition]:
    """Every route the skeleton registers; true only before the skeleton's routers were imported another way."""
    from tai42_skeleton.app.route_registry import load_all_routes

    return [
        _route_definition(method, route.path, _SKELETON, _SKELETON)
        for route in load_all_routes()
        for method in route.methods
    ]


def duplicates(definitions: list[Definition]) -> list[Violation]:
    """Each package's definition of a name another package defines too, but one that extends another package's."""
    by_name: dict[tuple[str, str], list[Definition]] = {}
    for definition in definitions:
        by_name.setdefault((definition.kind, definition.name), []).append(definition)
    violations: list[Violation] = []
    for (kind, name), same in by_name.items():
        defining = {definition.package for definition in same}
        places: dict[Path, set[str]] = {}
        for definition in same:
            if not definition.extends & defining:
                places.setdefault(definition.package, set()).add(definition.place)
        if len(places) > 1:
            violations += [
                Violation(
                    f"{kind} {name}: {package}",
                    ", ".join(sorted(places[package])),
                    f"the {_WORDS[kind]} {name}, which another package defines too",
                )
                for package in sorted(places)
            ]
    return violations


_WORDS = {
    "name": "public name",
    "export": "TypeScript export",
    "setting": "environment key",
    "route": "route",
}


def find_duplicate_names(root: Path) -> list[Violation]:
    """Every package's definition of a public name another defines too.

    Raises :class:`ValueError` for a kind the tree shows none of.
    """
    packages = shipped_packages(root)
    found = {
        "names": python_definitions(root, packages),
        "TypeScript exports": typescript_definitions(root),
        "environment keys": in_new_process(setting_definitions, packages),
        "plugin routes": plugin_route_definitions(root, packages),
        "skeleton routes": in_new_process(skeleton_route_definitions),
    }
    empty = [kind for kind, definitions in found.items() if not definitions]
    if empty:
        raise ValueError(f"the scan of {root} found no {', no '.join(empty)}")
    return duplicates([definition for definitions in found.values() for definition in definitions])


CHECK = Check(
    "duplicate-names",
    find_duplicate_names,
    "Import the definition that is there, or give the new one its own name. Where both must stand, "
    "allow the key of each with the reason.",
)
