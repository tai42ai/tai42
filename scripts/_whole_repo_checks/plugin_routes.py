"""The routes a package's plugin file declares."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tai42_contract.plugins.routes import RouteDecl
from tai42_kit.plugins.spec import load_plugin_spec

from _whole_repo_checks.shipped import ShippedPackage

_PLUGIN_SPEC = "tai-plugin.yml"


@dataclass(frozen=True)
class DeclaredRoute:
    """One ``row`` of the plugin file ``file``, repo-relative, with the full ``path`` it is served at."""

    file: Path
    path: str
    row: RouteDecl


def declared_routes(root: Path, package: ShippedPackage) -> list[DeclaredRoute]:
    """Every route the plugin file of ``package`` declares; none when it ships no such file."""
    file = package.member / "src" / package.name / _PLUGIN_SPEC
    if not (root / file).exists():
        return []
    return [
        DeclaredRoute(file, f"/api/{item.routes.base}{row.path}", row)
        for item in load_plugin_spec(root / file).provides
        if item.routes is not None
        for row in item.routes.paths
    ]
