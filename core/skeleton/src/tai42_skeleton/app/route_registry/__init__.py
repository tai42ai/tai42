"""The route-metadata registry — the single source of truth for the app's self-describing HTTP surface.

Every ``@tai42_app.http.custom_route(...)`` registration records a
:class:`RouteMetadata` entry here (see :mod:`tai42_skeleton.app.http`). Two
consumers read the registry through the shared enumeration primitive
:func:`load_api_routes`:

* the OpenAPI 3.1 emitter (:mod:`tai42_skeleton.cli.openapi`) and its coverage
  gate, which turns the registry into a spec and asserts every ``/api/*`` route
  self-describes; and
* the CLI↔route parity gate, which asserts every ``/api/*`` route has a terminal
  command.

The registry is populated purely by importing the router modules — no database,
Redis, or booted server — so the spec emits OFFLINE. The one exception is
:meth:`RouteRegistry.record_mounted`, which the serving app calls as it mounts each
MCP transport and the sub-MCP router: those paths are served by a mounted ASGI app
rather than a handler, so they exist only in a process that mounted them and are
marked ``mounted`` for the consumers that describe the handler surface alone.

Each route DECLARES its behavioral OpenAPI metadata (``reload_gated``,
``reads_body``, ``error_statuses``, ``success_status``) through
:class:`DeclaredRouteMetadata`: a route registered through the operations adapter
supplies it from its operation's metadata, and a native ``/api/*`` handler
passes it explicitly at its registration. A handler that declares nothing (a
route outside the ``/api/*`` spec surface, e.g. ``/health`` or ``/ready``)
records trivial defaults, since its behavioral metadata is never emitted.

``error_statuses`` are the statuses a route answers with the plain
``{"error": ...}`` envelope; ``error_models`` names those it answers with a model of
its own. Three other ``503`` answers are not among them, each
declared by a flag: the reload gate's constant-message reloading envelope with a
``Retry-After`` header (``reload_gated``), a leaving worker's refusal carrying its
``leaving`` reason (``answers_leaving``, which a route holding the writer's exit
answers too), and a landed change's owed completion, marked ``completion_owed`` and no
retriable refusal (``answers_completion_owed``). A route declaring ``503`` therefore
says it answers a PLAIN retriable ``503`` too, and a route with several sources
publishes a ``503`` admitting each of their bodies.

The per-method success CONTENT TYPE is the route's own ``success_media_types``
declaration: the default JSON surface answers the ``{"data": ...}`` envelope, while
a streaming, CSV, HTML, plain-text, or asset-serving route declares its own media
type, which the emitter publishes as declared.
"""

from __future__ import annotations

from tai42_skeleton.app.route_registry.generation_view import GenerationView
from tai42_skeleton.app.route_registry.metadata import (
    CORE_OWNER,
    CrossOwnerRouteCollisionError,
    DeclaredRouteMetadata,
    EpochRouteAuditError,
    RouteDoorError,
    RouteMetadata,
    RouteOwner,
)
from tai42_skeleton.app.route_registry.registry import RouteRegistry, route_registry
from tai42_skeleton.app.route_registry.route_action import (
    MOUNT_METHODS,
    Handler,
    RouteAction,
    derive_route_action,
    method_to_action,
)
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcher, RouteMatcherTable, build_route_matchers
from tai42_skeleton.app.route_registry.scan import (
    _import_all_router_modules,
    _SpecApp,
    _SpecLifecycle,
    load_all_routes,
    load_api_routes,
    route_action_violations,
)
from tai42_skeleton.app.route_shapes import Shape

__all__ = [
    "CORE_OWNER",
    "MOUNT_METHODS",
    "CrossOwnerRouteCollisionError",
    "DeclaredRouteMetadata",
    "EpochRouteAuditError",
    "GenerationView",
    "Handler",
    "RouteAction",
    "RouteDoorError",
    "RouteMatcher",
    "RouteMatcherTable",
    "RouteMetadata",
    "RouteOwner",
    "RouteRegistry",
    "Shape",
    "_SpecApp",
    "_SpecLifecycle",
    "_import_all_router_modules",
    "build_route_matchers",
    "derive_route_action",
    "load_all_routes",
    "load_api_routes",
    "method_to_action",
    "route_action_violations",
    "route_registry",
]
