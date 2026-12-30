"""The shared route matcher table the app-level middlewares match requests against.

A middleware that must answer "which served route covers this request?" — the rate
limiter (charging the matched route's family budget), the body-size cap (honouring the
matched route's declared bound) and the door deposit (the matched route's door) — compiles
the committed route generation (the routes the epoch serves) into an ordered table of matchers
and consults it per request. The compile, the serving order, the path each route is matched
on and the control-plane exclusion are identical for each; only the per-route payload each cares
about differs. That common machinery lives here once.

A :class:`RouteMatcher` carries the path matcher, the methods it answers (HEAD folded in wherever
GET is), the path template and a projected ``payload`` — whatever the consuming middleware needs
about the route, or ``None`` where it needs nothing. :func:`build_route_matchers` compiles a route
iterable through a projection into that table; :class:`RouteMatcherTable` holds it as a
:class:`~tai42_skeleton.app.route_registry.generation_view.GenerationView` of the committed generation
and answers the per-request lookup.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from starlette.routing import compile_path
from starlette.types import Scope

from tai42_skeleton.access_control.path_canon import decoded_request_path, sent_path_params, sent_request_path
from tai42_skeleton.app.route_registry.generation_view import GenerationView
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.serving_order import served_methods

if TYPE_CHECKING:
    from tai42_skeleton.app.route_registry.registry import RouteRegistry

__all__ = ["RouteMatcher", "RouteMatcherTable", "build_route_matchers"]


@dataclass(frozen=True)
class RouteMatcher[T]:
    """How a middleware recognises a request for one registered route.

    Carries the path matcher plus the ``payload`` a consuming middleware projected from the
    route's metadata.
    """

    pattern: re.Pattern[str]
    methods: frozenset[str]
    # The path TEMPLATE with every parameter as its ``{name}`` — the only request text a refusal
    # audit may record (a path-borne token never leaks).
    template: str
    payload: T
    # Whether the route is held out of the control-plane path spaces, as its serving router holds it.
    control_plane_excluded: bool
    # Whether its serving router matches it on the raw request path, so the table matches it there too.
    raw_path_matched: bool

    def path_params(self, scope: Scope, matched: re.Match[str]) -> dict[str, str]:
        """The path parameters of the request ``scope`` that ``matched`` this route, each its decoded text."""
        params = matched.groupdict()
        return sent_path_params(scope, params) if self.raw_path_matched else params


def build_route_matchers[T](
    routes: Iterable[RouteMetadata], project: Callable[[RouteMetadata], T | None]
) -> tuple[RouteMatcher[T | None], ...]:
    """Compile ``routes``, given in serving order, into a table of matchers in the same order.

    ``project`` returns the payload a route contributes, or ``None`` for a route it has nothing to
    say of (a body cap, for a route declaring no bound). Such a route keeps its place in the table:
    the requests it answers are no later route's.
    """
    matchers: list[RouteMatcher[T | None]] = []
    for meta in routes:
        pattern, template, _ = compile_path(meta.path)
        matchers.append(
            RouteMatcher(
                pattern=pattern,
                methods=served_methods(meta.methods),
                template=template,
                payload=project(meta),
                control_plane_excluded=meta.control_plane_excluded,
                raw_path_matched=meta.raw_path_matched,
            )
        )
    return tuple(matchers)


class RouteMatcherTable[T]:
    """A matcher table of the registry's committed route generation, rebuilt when the registry version moves."""

    def __init__(self, project: Callable[[RouteMetadata], T | None], registry: RouteRegistry) -> None:
        """Build matchers from ``registry``'s committed generation through ``project``."""
        self._registry = registry
        self._view: GenerationView[tuple[RouteMatcher[T | None], ...]] = GenerationView(
            registry, lambda routes: build_route_matchers(routes, project)
        )

    def matcher_for(self, scope: Scope) -> RouteMatcher[T] | None:
        """The matcher of the route the router answers the request ``scope`` with, or ``None``."""
        found = self.match_for(scope)
        return None if found is None else found[0]

    def match_for(self, scope: Scope) -> tuple[RouteMatcher[T], re.Match[str]] | None:
        """The matcher of the route the router answers the request ``scope`` with, and its path match.

        ``None`` for a scope with no method, a request no route covers, and one answered by a route
        the projection has nothing to say of. Each route is matched on the path its serving router
        matches it on; a route held out of the control plane never covers a path under a
        control-plane prefix.
        """
        method = scope.get("method")
        if method is None:
            return None
        method = method.upper()
        decoded_path, sent_path = decoded_request_path(scope), sent_request_path(scope)
        for matcher in self._view.current():
            path = sent_path if matcher.raw_path_matched else decoded_path
            if path is None or method not in matcher.methods or not (matched := matcher.pattern.fullmatch(path)):
                continue
            if self._registry.holds_out(path, control_plane_excluded=matcher.control_plane_excluded):
                continue
            return None if matcher.payload is None else (cast("RouteMatcher[T]", matcher), matched)
        return None

    def reset(self) -> None:
        """Drop the table so the next lookup recompiles it."""
        self._view.reset()
