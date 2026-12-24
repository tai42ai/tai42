"""Finds an import that crosses the layers of the packages, in Python and in TypeScript.

The Python layers, highest first; a package imports only those below it, and packages of one line never import each
other, but for the end-to-end packages, which are one suite in one distribution:

    the end-to-end packages
    the skeleton | every plugin
    the kit | the command-line client
    the contract

No plugin imports the command-line client. An import under ``TYPE_CHECKING`` counts.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any

import grimp
from importlinter import Contract, configuration
from importlinter.contracts.forbidden import ForbiddenContract
from importlinter.contracts.layers import LayersContract

from _whole_repo_checks.allow_list import Violation
from _whole_repo_checks.check import Check
from _whole_repo_checks.node_tools import NODE_TOOLS, run_node_tool
from _whole_repo_checks.offline_app import offline_app
from _whole_repo_checks.shipped import ShippedPackage, shipped_packages, web_packages

_CLIENT = "core/cli"
_LAYERS = (("e2e",), ("core/skeleton", "plugins/*"), ("core/kit", _CLIENT), ("core/contract",))


def _packages_in(packages: list[ShippedPackage], pattern: str) -> list[str]:
    return [package.name for package in packages if package.member.full_match(pattern)]


def _layers(packages: list[ShippedPackage]) -> list[list[str]]:
    layers = [[name for pattern in patterns for name in _packages_in(packages, pattern)] for patterns in _LAYERS]
    placed = {name for layer in layers for name in layer}
    unplaced = [package.name for package in packages if package.name not in placed]
    if unplaced or not all(layers):
        raise ValueError(f"the layers do not fit the workspace: {unplaced} in no layer, the layers hold {layers}")
    return layers


def _contracts(packages: list[ShippedPackage]) -> list[Contract]:
    end_to_end, *independent = _layers(packages)
    layers = [" : ".join(end_to_end), *(" | ".join(layer) for layer in independent)]
    session = {"root_packages": [package.name for package in packages]}
    plugins_apart_from_the_client = {
        "source_modules": _packages_in(packages, "plugins/*"),
        "forbidden_modules": _packages_in(packages, _CLIENT),
        # An indirect way from a plugin to the client holds a direct crossing, which is reported by itself.
        "allow_indirect_imports": "true",
    }
    return [
        LayersContract("Each package imports only the packages below it", session, {"layers": layers}),
        ForbiddenContract("No plugin imports the command-line client", session, plugins_apart_from_the_client),
    ]


def graph_roots(package: ShippedPackage) -> list[str]:
    """The package and each topmost directory of it without an ``__init__.py``.

    The graph is read from these: it skips such a directory unless it is a root of its own.
    """
    regular = {path.parent for path in package.modules.values() if path.name == "__init__.py"}
    top = package.member / "src"
    bare: set[str] = set()
    for path in package.modules.values():
        inside = path.relative_to(top).parts[:-1]
        directories = [inside[: depth + 1] for depth in range(1, len(inside))]
        first = next((parts for parts in directories if top.joinpath(*parts) not in regular), None)
        if first is not None:
            bare.add(".".join(first))
    return [package.name, *sorted(bare)]


def _import_graph(packages: list[ShippedPackage]) -> grimp.ImportGraph:
    # Finding a root imports its parent package, which may register with the app.
    with offline_app():
        graph = grimp.build_graph(*(root for package in packages for root in graph_roots(package)), cache_dir=None)
    unread = sorted({module for package in packages for module in package.modules} - graph.modules)
    if unread:
        raise ValueError(f"the import graph misses {', '.join(unread)}")
    return graph


def _direct_crossings(metadata: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """The one-import chains of a broken contract; a longer chain only leads up to one of them."""
    chains = [route["chain"] for layer in metadata.get("invalid_dependencies", []) for route in layer["routes"]]
    chains += [chain for pair in metadata.get("invalid_chains", []) for chain in pair["chains"]]
    for chain in chains:
        if len(chain) == 1:
            yield chain[0]


def python_crossings(packages: list[ShippedPackage]) -> list[Violation]:
    """Every import of ``packages`` that crosses their layers. Raises :class:`ValueError` for a module left unread."""
    configuration.configure()
    contracts = _contracts(packages)
    graph = _import_graph(packages)
    files = {module: path for package in packages for module, path in package.modules.items()}
    violations: list[Violation] = []
    for contract in contracts:
        check = contract.check(graph=deepcopy(graph), verbose=False)
        crossings = list(_direct_crossings(check.metadata))
        if check.kept is bool(crossings):
            raise ValueError(f"{contract.name}: kept is {check.kept}, with the crossings {crossings}")
        violations += [
            Violation(
                f"python {crossing['importer']} -> {crossing['imported']}",
                f"{files[crossing['importer']]}:{min(crossing['line_numbers'])}",
                f"{crossing['importer']} imports {crossing['imported']}: {contract.name}",
            )
            for crossing in crossings
        ]
    return violations


def typescript_crossings(root: Path) -> list[Violation]:
    """Every import that breaks a rule between the web packages. Raises :class:`ValueError` for a file unread."""
    packages = web_packages(root)
    files = [str(path) for path in packages]
    if not files:
        raise ValueError(f"no TypeScript or JavaScript file found under {root}")
    config = str(NODE_TOOLS / "dependency-cruiser.cjs")
    names = json.dumps(sorted({str(package) for package in packages.values()}))
    arguments = ["--config", config, "--output-type", "json", *files]
    report = json.loads(run_node_tool("depcruise", *arguments, cwd=root, env={"WEB_PACKAGES": names}))
    unread = sorted(set(files) - {module["source"] for module in report["modules"]})
    if unread:
        raise ValueError(f"dependency-cruiser did not read {', '.join(unread)}")
    comments = {rule["name"]: rule["comment"] for rule in report["summary"]["ruleSetUsed"]["forbidden"]}
    return [
        Violation(
            f"typescript {broken['rule']['name']}: {broken['from']} -> {broken['to']}",
            broken["from"],
            f"it imports {broken['to']}: {comments[broken['rule']['name']]}",
        )
        for broken in report["summary"]["violations"]
    ]


def find_layer_crossings(root: Path) -> list[Violation]:
    """Every import between packages that goes against their layers."""
    return python_crossings(shipped_packages(root)) + typescript_crossings(root)


CHECK = Check(
    "import-layers",
    find_layer_crossings,
    "Move what is shared to a package both may import, or reach it through a seam the lower package declares.",
)
