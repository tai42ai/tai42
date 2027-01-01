"""A value derived from the committed route generation, memoized against the registry version."""

from __future__ import annotations

from typing import Any, cast

from tai42_skeleton.app.route_registry.generation_view import GenerationView
from tai42_skeleton.app.route_registry.metadata import RouteMetadata


class _Registry:
    """A stand-in registry: its committed routes and its version, counting each listing by the version it saw."""

    def __init__(self, routes: list[str]) -> None:
        self.routes = routes
        self.version = 1
        self.listed: list[int] = []

    def serving_routes(self) -> list[str]:
        self.listed.append(self.version)
        return list(self.routes)


def _view(registry: _Registry) -> GenerationView[tuple[RouteMetadata, ...]]:
    # The stand-in's rows are paths; the view hands them to its build untouched.
    return GenerationView(cast(Any, registry), tuple)


def test_the_value_is_built_on_the_first_read_and_kept_while_the_version_stands() -> None:
    registry = _Registry(["/a"])
    view = _view(registry)
    assert registry.listed == []

    assert view.current() == ("/a",)
    assert view.current() == ("/a",)
    assert registry.listed == [1]


def test_the_value_is_rebuilt_once_the_version_moves() -> None:
    registry = _Registry(["/a"])
    view = _view(registry)
    view.current()

    registry.routes.append("/b")
    registry.version += 1

    assert view.current() == ("/a", "/b")
    assert registry.listed == [1, 2]


def test_a_record_taken_while_the_value_builds_is_read_by_the_next_read() -> None:
    # The version is read BEFORE the build, so the value can only ever UNDER-claim: a route
    # recorded while it builds leaves the held version behind the registry's.
    class _Racing(_Registry):
        def serving_routes(self) -> list[str]:
            listed = super().serving_routes()
            if len(self.listed) == 1:
                self.routes.append("/raced")
                self.version += 1
            return listed

    registry = _Racing(["/a"])
    view = _view(registry)

    assert view.current() == ("/a",)
    assert view.current() == ("/a", "/raced")
    assert registry.listed == [1, 2]


def test_reset_drops_the_value_so_the_next_read_rebuilds() -> None:
    registry = _Registry(["/a"])
    view = _view(registry)
    view.current()

    view.reset()
    view.current()

    assert registry.listed == [1, 1]
