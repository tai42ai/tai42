"""The doors that exist only once the shipped packages are imported, and the functions each one's calls reach.

A module registers its doors once, at its first import, so each list is made in a new process.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from _whole_repo_checks.call_graph import call_graph
from _whole_repo_checks.given_jobs import given_jobs
from _whole_repo_checks.offline_app import import_shipped_modules, in_new_process, offline_app
from _whole_repo_checks.plugin_routes import declared_routes
from _whole_repo_checks.settlement import function_name
from _whole_repo_checks.source_calls import product_calls, product_modules, product_packages

_REGISTERS_A_BACKEND = "register_task_branches"


@dataclass(frozen=True)
class PublicPluginRoute:
    """A route a plugin serves without a credential: one method of one full path."""

    package: str
    method: str
    path: str
    place: str
    reaches: frozenset[str]


@dataclass(frozen=True)
class BackendJob:
    """A function a backend plugin gives its queue library to run.

    Where the source does not say which function is given, ``name`` is the giving function with the expression it
    gives, and ``reaches`` is ``None``.
    """

    name: str
    place: str
    reaches: frozenset[str] | None


def _place(root: Path, function: Callable[..., Any]) -> str:
    code = function.__code__
    return f"{Path(code.co_filename).relative_to(root)}:{code.co_firstlineno}"


def _name(function: Callable[..., Any]) -> str:
    name = function_name(function)
    if name is None:
        raise TypeError(f"no function of the product with a source: {function!r}")
    return name


def _find_public_routes(root: Path) -> list[tuple[str, str, str, str, str]]:
    """The package, the method, the full path, the place and the handler's dotted name of each public route."""
    packages = [package for package in product_packages(root) if package.member.parts[0] == "plugins"]
    with offline_app() as app:
        import_shipped_modules(packages)
    routes: list[tuple[str, str, str, str, str]] = []
    for package in packages:
        handlers = {
            (route.path, method): route.handler
            for route in app.http.routes
            if route.handler.__module__.partition(".")[0] == package.name
            for method in route.methods
        }
        for route in declared_routes(root, package):
            for method in route.row.methods if route.row.public else ():
                registered = (route.row.path, method)
                if registered not in handlers:
                    raise ValueError(
                        f"{package.name}: no module registers the declared route {method} {route.row.path}"
                    )
                handler = handlers[registered]
                name = _name(handler)
                routes.append((package.name, method, route.path, _place(root, handler), name))
    return routes


def public_plugin_routes(root: Path) -> list[PublicPluginRoute]:
    """Every route a plugin of the tree at ``root`` declares public; raises :class:`ValueError` when there is none."""
    routes = in_new_process(_find_public_routes, root)
    if not routes:
        raise ValueError(f"no public plugin route found under {root}")
    graph = call_graph(root)
    return [
        PublicPluginRoute(package, method, path, place, graph.reached_from([handler]))
        for package, method, path, place, handler in routes
    ]


def _find_backend_jobs(root: Path) -> list[tuple[str, str, bool]]:
    """The name and the place of each job, with whether the source says which function it is."""
    packages = product_packages(root)
    modules = product_modules(root)
    backends = {
        call.module.package
        for call in product_calls(root)
        # Only a plugin is a backend.
        if call.name == _REGISTERS_A_BACKEND and call.module.path.parts[0] == "plugins"
    }
    with offline_app():
        import_shipped_modules(package for package in packages if package.name in backends)
    jobs: dict[str, tuple[str, str, bool]] = {}
    for backend in sorted(backends):
        found: dict[str, tuple[str, str, bool]] = {}
        for given in given_jobs([module for module in modules if module.package == backend]):
            if given.function is None:
                door = f"{given.door} {given.source}"
                found[door] = (door, given.place, False)
            else:
                door = _name(given.function)
                found[door] = (door, _place(root, given.function), True)
        if not found:
            raise ValueError(f"{backend}: no job found")
        jobs |= found
    return list(jobs.values())


def backend_jobs(root: Path) -> list[BackendJob]:
    """Every job of every backend plugin of the tree at ``root``.

    Raises :class:`ValueError` when there is no backend plugin, or one that gives no job.
    """
    jobs = in_new_process(_find_backend_jobs, root)
    if not jobs:
        raise ValueError(f"no backend plugin found under {root}")
    graph = call_graph(root)
    return [BackendJob(name, place, graph.reached_from([name]) if is_said else None) for name, place, is_said in jobs]
