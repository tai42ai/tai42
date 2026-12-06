"""The shared route matcher table the app-level middlewares match requests against.

A middleware that must answer "which served route covers this request?" — the rate
limiter (charging the matched route's family budget), the body-size cap (honouring the
matched route's declared bound) and the door deposit (the matched route's door) — compiles
the committed route generation (the routes the epoch serves) into an ordered table of matchers
and consults it per request. The compile, the specificity ordering, the control-plane exclusion
and the registry-version memo are identical for each; only the per-route payload each cares
about differs. That common machinery lives here once.

A :class:`RouteMatcher` carries the path matcher, the methods it answers (HEAD folded in wherever
GET is), the path template, the static-prefix length that orders the table most-specific
first, and a projected ``payload`` — whatever the consuming middleware needs about the
route. :func:`build_route_matchers` compiles a route iterable through a projection into that
ordered table; :class:`RouteMatcherTable` wraps it with the registry-version memo and the per-request
lookup.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from starlette.routing import compile_path

from tai42_skeleton.app.route_registry.metadata import RouteMetadata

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
    # The path TEMPLATE with every parameter as its ``{name}`` — the specificity tiebreak
    # and the only request text a refusal audit may record (a path-borne token never leaks).
    template: str
    # Characters before the first path parameter — the primary specificity ordering, so a
    # concrete route always outranks a more general one (the SPA catch-all) that also matches.
    static_prefix_length: int
    payload: T
    # Whether the route is held out of the control-plane path spaces, as its serving router holds it.
    control_plane_excluded: bool = False


def build_route_matchers[T](
    routes: Iterable[RouteMetadata], project: Callable[[RouteMetadata], T | None]
) -> tuple[RouteMatcher[T], ...]:
    """Compile the routes ``project`` accepts into an ordered table of matchers, most specific first.

    ``project`` returns the payload a route contributes, or ``None`` to skip it (a body cap
    skips every route declaring no bound; the rate limiter projects them all). Ordering is by
    static prefix length then template length, both descending, so a concrete route always
    out-matches a more general one that also covers the path.
    """
    matchers: list[RouteMatcher[T]] = []
    for meta in routes:
        payload = project(meta)
        if payload is None:
            continue
        pattern, template, _ = compile_path(meta.path)
        methods = {method.upper() for method in meta.methods}
        if "GET" in methods:
            # Starlette answers HEAD from a GET route; a matcher must see the same.
            methods.add("HEAD")
        parameter = meta.path.find("{")
        matchers.append(
            RouteMatcher(
                pattern=pattern,
                methods=frozenset(methods),
                template=template,
                static_prefix_length=len(meta.path) if parameter == -1 else parameter,
                payload=payload,
                control_plane_excluded=meta.control_plane_excluded,
            )
        )
    matchers.sort(key=lambda matcher: (matcher.static_prefix_length, len(matcher.template)), reverse=True)
    return tuple(matchers)


class RouteMatcherTable[T]:
    """A matcher table of the registry's committed route generation, memoized against the registry version.

    A commit of a new generation bumps the version, so the next lookup rebuilds from the routes
    the epoch serves now.
    """

    def __init__(self, project: Callable[[RouteMetadata], T | None], registry: RouteRegistry) -> None:
        """Build matchers from ``registry``'s committed generation through ``project``."""
        self._project = project
        self._registry = registry
        self._memo: tuple[int, tuple[RouteMatcher[T], ...]] | None = None

    def matcher_for(self, method: str, path: str) -> RouteMatcher[T] | None:
        """The most specific served route covering this request, or ``None`` when none matches.

        A route held out of the control plane never covers a path under a control-plane prefix.
        """
        if self._memo is None or self._memo[0] != self._registry.version:
            # Read the version BEFORE the build, so the memo can only ever UNDER-claim: a route
            # recorded while the table compiles leaves the stored version behind the registry's and
            # the next request rebuilds. Reading it after would stamp the table with a version whose
            # routes it does not hold.
            version = self._registry.version
            self._memo = (version, build_route_matchers(self._registry.live_routes(), self._project))
        for matcher in self._memo[1]:
            if method not in matcher.methods or not matcher.pattern.fullmatch(path):
                continue
            if matcher.control_plane_excluded and self._registry.under_control_plane(path):
                continue
            return matcher
        return None

    def reset(self) -> None:
        """Drop the memoized table so the next lookup recompiles it.

        Production invalidation rides the registry version; this serves a settings reset and a
        registry whose records were replaced wholesale instead of recorded.
        """
        self._memo = None
