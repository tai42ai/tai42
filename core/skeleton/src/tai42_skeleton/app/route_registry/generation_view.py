"""A value derived from the route registry's committed generation, rebuilt whenever the registry version moves.

Every record and every commit bumps the registry version, so a derived table memoized on it follows the
routes the epoch serves with no invalidation of its own.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from tai42_skeleton.app.route_registry.metadata import RouteMetadata

if TYPE_CHECKING:
    from tai42_skeleton.app.route_registry.registry import RouteRegistry

__all__ = ["GenerationView"]


class GenerationView[T]:
    """A value ``build`` derives from the committed generation's routes, memoized against the registry version.

    ``build`` is given the routes in serving order (:meth:`RouteRegistry.serving_routes`).
    """

    def __init__(self, registry: RouteRegistry, build: Callable[[list[RouteMetadata]], T]) -> None:
        """Derive the value from ``registry``'s committed generation through ``build``."""
        self._registry = registry
        self._build = build
        self._held: tuple[int, T] | None = None

    def current(self) -> T:
        """The value of the committed generation as the registry stands now."""
        if self._held is None or self._held[0] != self._registry.version:
            # Read the version BEFORE the build, so the value can only ever UNDER-claim: a route
            # recorded while it builds leaves the held version behind the registry's and the next
            # read rebuilds. Reading it after would stamp the value with a version whose routes it
            # does not hold.
            version = self._registry.version
            self._held = (version, self._build(self._registry.serving_routes()))
        return self._held[1]

    def reset(self) -> None:
        """Drop the held value so the next read rebuilds it.

        Production invalidation rides the registry version; this serves a settings reset and a
        registry whose records were replaced wholesale instead of recorded.
        """
        self._held = None
