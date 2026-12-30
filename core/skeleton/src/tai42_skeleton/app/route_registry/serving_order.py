"""The order the server tries its routes in, and the route that answers a path under it.

The router serves the FIRST route that matches a request, so every table that attributes a request
to a route walks the routes in this one order and takes the first match too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from starlette.routing import compile_path

from tai42_skeleton.access_control.path_canon import routed_path
from tai42_skeleton.app.route_registry.metadata import RouteMetadata

if TYPE_CHECKING:
    from tai42_skeleton.app.route_registry.registry import RouteRegistry

__all__ = ["ServingTable", "in_serving_order", "path_pattern", "served_methods"]


def in_serving_order(recorded: Iterable[RouteMetadata]) -> list[RouteMetadata]:
    """``recorded``, given in the order the routes were registered, in the order the router tries them.

    The mounts ahead of the handlers, the handlers as registered, the mounts behind them, then the
    catch-all held out of the control plane, which answers only what nothing else claims.
    """
    ahead: list[RouteMetadata] = []
    handlers: list[RouteMetadata] = []
    behind: list[RouteMetadata] = []
    catch_all: list[RouteMetadata] = []
    for meta in recorded:
        if meta.mounted:
            (ahead if meta.ahead_of_handlers else behind).append(meta)
        else:
            (catch_all if meta.control_plane_excluded else handlers).append(meta)
    return [*ahead, *handlers, *behind, *catch_all]


def served_methods(methods: Iterable[str]) -> frozenset[str]:
    """The methods the router serves a route declaring ``methods`` on: ``GET`` answers ``HEAD`` too."""
    declared = frozenset(method.upper() for method in methods)
    return declared | {"HEAD"} if "GET" in declared else declared


def path_pattern(template: str) -> re.Pattern[str]:
    """The router's own pattern of route ``template``, over routed paths (:func:`routed_path`)."""
    return compile_path(routed_path(template))[0]


@dataclass(frozen=True)
class _Row:
    pattern: re.Pattern[str]
    methods: frozenset[str]
    meta: RouteMetadata


class ServingTable:
    """Which route the router answers a request with, over routes given in serving order."""

    def __init__(self, routes: Iterable[RouteMetadata], registry: RouteRegistry) -> None:
        """Compile ``routes``, given in serving order, each held out where ``registry`` holds it out."""
        self._registry = registry
        self._rows = [
            _Row(pattern=path_pattern(meta.path), methods=served_methods(meta.methods), meta=meta) for meta in routes
        ]

    def answering(self, path: str, method: str) -> RouteMetadata | None:
        """The route that answers ``method`` on the routed ``path``, or ``None``.

        A request no route serves is redirected by the router to its address with the closing slash
        added or dropped, so the route serving that address answers for it.
        """
        served = self._first_serving(path, method)
        if served is not None or path == "/":
            return served
        return self._first_serving(path.removesuffix("/") if path.endswith("/") else f"{path}/", method)

    def _first_serving(self, path: str, method: str) -> RouteMetadata | None:
        for row in self._rows:
            if (
                method in row.methods
                and row.pattern.fullmatch(path)
                and not self._registry.holds_out(path, control_plane_excluded=row.meta.control_plane_excluded)
            ):
                return row.meta
        return None
