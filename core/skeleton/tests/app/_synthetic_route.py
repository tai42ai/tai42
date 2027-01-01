"""A synthetic ``POST`` route served through the HTTP surface: its registration onto a recording route table and
the reload gate it is served under."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import DeclaredRouteMetadata
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app import http as app_http
from tai42_skeleton.app.route_registry.registry import RouteRegistry

Handler = Callable[[Request], Awaitable[Response]]


class ServedRoutes:
    """The serving route table the surface hands each served handler to, in order."""

    def __init__(self) -> None:
        self.served: list[Any] = []

    def custom_route(self, path: str, methods: list[str], name: str | None, include_in_schema: bool):
        def register(fn: Any) -> Any:
            self.served.append(fn)
            return fn

        return register


class _ServedApp:
    """An app whose server is the recording route table."""

    def __init__(self, served: ServedRoutes) -> None:
        self._fast_mcp = served


def register_synthetic_route(
    monkeypatch: pytest.MonkeyPatch, handler: Handler, *, path: str, summary: str, declared: DeclaredRouteMetadata
) -> tuple[RouteRegistry, ServedRoutes, Any]:
    """Register ``handler`` as a write ``POST path`` on a fresh route registry.

    Returns the registry, the served route table and the handler ``custom_route`` returned.
    """
    registry = RouteRegistry()
    monkeypatch.setattr(app_http, "route_registry", registry)
    served = ServedRoutes()
    surface = app_http.HttpSurface(_ServedApp(served))
    returned = surface.custom_route(
        path,
        methods=["POST"],
        summary=summary,
        tags=["synthetic"],
        response_model=None,
        no_body_reason="synthetic",
        action="write",
        declared=declared,
        door=TEST_ROUTES_DOOR.name,
    )(handler)
    return registry, served, returned


def reload_gate_reading(*, reloading: bool) -> SimpleNamespace:
    """A reload gate reading as ``reloading`` that rejects with the real gate's response."""

    def reject() -> Response:
        from tai42_skeleton.app.reload_gate import reload_gate

        return reload_gate.reject_response()

    return SimpleNamespace(reloading=reloading, reject_response=reject)
