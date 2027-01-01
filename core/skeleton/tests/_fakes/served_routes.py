"""Route registries serving a chosen set of operations, for a projection built over a test registry."""

from __future__ import annotations

from tai42_kit.doors import register_door
from tests._route_door import TEST_ROUTES_DOOR
from tests._route_generations import ProbeRoute, record_route

from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.route_action import derive_route_action
from tai42_skeleton.operations import OperationRegistry
from tai42_skeleton.operations.adapter import attach_operation_route
from tai42_skeleton.operations.registry import OperationMetadata


def routes_serving(*operations: OperationMetadata) -> RouteRegistry:
    """A route registry whose committed generation serves the route of each of ``operations``.

    An operation no route was attached to gets one attached first. The routes' door is declared first: a boot
    entered before rebuilds the door registry.
    """
    register_door(TEST_ROUTES_DOOR)
    routes = RouteRegistry()
    for op in operations:
        path, method = op.route_template, op.http_method
        if path is None or method is None:
            path, method = f"/api/served/{op.name}", "POST"
            attach_operation_route(op, path=path, method=method)
        record_route(
            routes, ProbeRoute(path=path, methods=(method,), name=op.name, action=derive_route_action((method,)))
        )
    return routes


def routes_serving_every_operation_of(registry: OperationRegistry) -> RouteRegistry:
    """A route registry serving the route of every operation ``registry`` holds in the generation being built."""
    return routes_serving(*registry.all_staged())
