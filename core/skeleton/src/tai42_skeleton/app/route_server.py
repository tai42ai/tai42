"""What the HTTP surface asks of the app it serves: a server to register each custom route on."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from tai42_skeleton.app.route_registry.route_action import Handler


class RouteServer(Protocol):
    """A server custom routes are registered on."""

    def custom_route(
        self, path: str, methods: list[str], name: str | None, include_in_schema: bool
    ) -> Callable[[Handler], Handler]:
        """Return the decorator that serves a handler at ``path``."""
        ...


class RouteServingApp(Protocol):
    """An app whose custom routes are served by its ``_fast_mcp`` server."""

    @property
    def _fast_mcp(self) -> RouteServer: ...
