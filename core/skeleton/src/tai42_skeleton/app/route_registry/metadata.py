"""Route metadata + owner value types and the route-registry errors.

The self-describing shape each registered route carries and the loud failures it raises.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel
from tai42_contract.app import DeclaredRouteMetadata, RateLimitBudget
from tai42_contract.errors import CallerFacingError

from tai42_skeleton.app.route_registry.route_action import RouteAction
from tai42_skeleton.app.route_shapes import Shape

__all__ = [
    "CORE_OWNER",
    "CrossOwnerRouteCollisionError",
    "DeclaredRouteMetadata",
    "EpochRouteAuditError",
    "RouteDoorError",
    "RouteMetadata",
    "RouteOwner",
]


class CrossOwnerRouteCollisionError(RuntimeError, CallerFacingError):
    """A route registration whose shape+methods collide with a DIFFERENT owner's registered route.

    Raised to kill silent registry shadowing by construction — one owner per route, enforced at
    registration.
    """


class RouteDoorError(ValueError):
    """A route registration naming a door the registry does not hold, or one its publicness contradicts.

    A public route under a ``caller`` door binds nobody; an authenticated route under a ``public``
    door demands a credential its door never reads. Raised at registration, naming the route and
    the door.
    """


class EpochRouteAuditError(RuntimeError, CallerFacingError):
    """An epoch rebuild dropped EVERY HTTP route of a plugin still declared in the manifest.

    Raised before the atomic commit so the build discards the staged generation and the OLD
    epoch keeps serving — a loud reload failure instead of a silent route unmount.
    """


@dataclass(frozen=True)
class RouteOwner:
    """Who registered a route: ``core`` for a native/operator route, ``plugin`` for a plugin route.

    For a plugin route ``owner_ref`` is the ``namespace/name`` listing and ``item_name`` the
    provided item. The identity the cross-owner collision check compares — one owner per route
    shape.
    """

    kind: Literal["core", "plugin"] = "core"
    owner_ref: str | None = None
    item_name: str | None = None


CORE_OWNER = RouteOwner(kind="core")


@dataclass(frozen=True)
class RouteMetadata:
    """One self-describing route: its wire shape plus the OpenAPI metadata downstream gates consume.

    Consumed by the emitter and the coverage/parity gates.
    """

    path: str
    methods: tuple[str, ...]
    name: str
    summary: str
    description: str
    tags: tuple[str, ...]
    authed: bool
    request_model: type[BaseModel] | None
    response_model: type[BaseModel] | None
    reload_gated: bool
    # Whether the operation changes this worker's own configuration or fleet: its edge holds the
    # worker's exit from before the handler runs (``WriterExitScope.hold_exit``) and refuses it on a
    # worker that decided to leave (``WorkerLeavingError``, 503).
    holds_writer_exit: bool
    reads_body: bool
    # Whether the route answers the leaving ``503`` (``WorkerLeavingError``'s own body): every route
    # that holds the writer's exit, and one that relays the refusal of a change it runs.
    answers_leaving: bool
    error_statuses: tuple[int, ...]
    success_status: int
    additional_success_statuses: tuple[int, ...]
    success_media_types: dict[str, tuple[str, ...]]
    action: RouteAction
    # The registry name of the door the route is entered through.
    door: str
    # Whether this route is a caller SELF-SERVICE surface: a non-admin editor/viewer may
    # invoke it even under an otherwise admin-gated prefix. The base-tier jq of a
    # non-admin role reads it as ``.request.self_service`` (see
    # ``tai42_skeleton.access_control.role_surface``), so a provider that ships a self-service route
    # under ``/api/auth`` keeps it reachable for non-admins without the platform naming it.
    self_service: bool = False
    # Whether this route is reachable by ANY authenticated identity, whatever its scopes and
    # whatever the route table maps (an identity-introspection route). The resource guard and
    # the capability projection admit it before table resolution; the base-tier jq still
    # applies, and an unauthenticated caller is denied 401. Only an authenticated route
    # declares it.
    any_authenticated: bool = False
    # Whether this route is a pre-authentication surface (login, recovery, claim exchange):
    # the auth backend never verifies a credential presented on it, so a stale one cannot
    # lock a caller out of the door that replaces it, and the tool edge runs no policy layer
    # for it. Only a public route declares it.
    pre_auth: bool = False
    # A model whose fields the emitter publishes as ``in: query`` parameters for ANY
    # method, additive to ``request_model`` (which stays a body on a write, query on a
    # read). It is the only way a WRITE-method door documents the query it reads.
    query_model: type[BaseModel] | None = None
    destructive: bool = False
    # The body of each refusal the route answers with a model of its own in place of the plain
    # ``{"error": ...}`` envelope, by status; wrapped as the success body is.
    error_models: Mapping[int, type[BaseModel]] = field(default_factory=dict[int, type[BaseModel]])
    # Whether the route answers the ``503`` of a change that landed whose completion is owed
    # (``CompletionOwedError``'s own body), published as landed, not retriable.
    answers_completion_owed: bool = False
    # A surface served by a MOUNTED ASGI app (an MCP transport, the sub-MCP mount),
    # recorded by :meth:`RouteRegistry.record_mounted` so the registry describes the
    # WHOLE served surface. It is not a handler route: it carries no feature tags and
    # its credential gate is the mount's own, so every consumer that describes the
    # HANDLER surface skips it and only the ones asking "is this path served, and is it
    # credential-gated?" (the rate limiter) read it.
    mounted: bool = False
    # Who registered the route (:class:`RouteOwner`): ``core`` for a native/operator
    # route, ``plugin`` for a declared plugin route. The cross-owner collision check
    # keys on it.
    owner: RouteOwner = CORE_OWNER
    # The resolved absolute base (``/api/<base>``) a plugin route's item is mounted under on
    # this registration pass, ``None`` for a core route. A studio plugin reads its own items'
    # bases off the committed generation through it (``mount_map.package_mounts``).
    mount_base: str | None = None
    # Whether the route answers UNAUTHENTICATED — the negation of ``authed``, kept as
    # the explicit declared flag the verifier's declared-public tier reads to grant the
    # public resource id regardless of owner.
    public: bool = False
    # Whether the serving router matches this route on the RAW request path (see
    # :meth:`RouteRegistry.mark_raw_path_matched` and ``HttpSurface.use_raw_path_key``),
    # so a percent-encoded slash inside a path parameter (a state record ``{key}``) stays
    # ONE segment. The access-control resolver reads this flag to fail closed: a request
    # whose canonical path carries an encoded slash may resolve ONLY to a raw-path-matched
    # route, because every other route is matched by Starlette on the decoded path and
    # authz must never reason on a different form than the router.
    raw_path_matched: bool = False
    # Whether a ``mounted`` surface is tried before every handler route (an MCP transport) or after
    # them (the sub-MCP mount). Meaningless on a handler route.
    ahead_of_handlers: bool = False
    # Whether the serving router holds this route out of the control-plane path spaces, so a
    # path under a control-plane prefix is never served by it (the Studio SPA catch-all, see
    # :meth:`RouteRegistry.mark_control_plane_excluded` and ``HttpSurface.use_spa_fallback_route``).
    # Every table that attributes a request to a route reads the same exclusion.
    control_plane_excluded: bool = False
    # The justification a route with no ``{"data": <model>}`` JSON body declares in
    # place of a ``response_model`` (mutually exclusive with it — see
    # :meth:`RouteRegistry.record`). The emitter surfaces it on the None-branch success
    # response so a bodyless route is a declared, described exception, never a silent
    # empty ``data``.
    no_body_reason: str | None = None
    # Whether the JSON success body is wrapped in the ``{"data": <response_model>}``
    # envelope (the default) or is the ``response_model``'s schema DIRECTLY at the top
    # level (a RAW non-enveloped body). An unwrapped route ALWAYS carries a
    # ``response_model`` — the record guard refuses ``enveloped=False`` with a bare
    # ``None`` — so the emitter renders its 200 body as the model's ``$ref`` with no
    # ``data`` wrapper.
    enveloped: bool = True
    # A per-route override of the app-wide request body cap
    # (``TAI_BODY_LIMIT_MAX_BODY_BYTES``), mirrored from the route's
    # :attr:`DeclaredRouteMetadata.max_body_bytes`. ``BodyLimitMiddleware`` honours it for the
    # matched route — both the up-front Content-Length reject and the running-total guard — instead of
    # the global default; ``None`` = the global default applies.
    max_body_bytes: int | None = None
    # The route's body bound resolved per request from its path parameters, in place of
    # ``max_body_bytes``, mirrored from the route's
    # :attr:`DeclaredRouteMetadata.resolve_max_body_bytes`; ``None`` = not resolved per request.
    resolve_max_body_bytes: Callable[[Mapping[str, str]], Awaitable[int]] | None = None
    # The model of each request body read as another media type than JSON, by that media type,
    # mirrored from the route's :attr:`DeclaredRouteMetadata.request_models_by_media_type`.
    request_models_by_media_type: Mapping[str, type[BaseModel]] = field(default_factory=dict[str, type[BaseModel]])
    # The ``413`` text ``BodyLimitMiddleware`` answers past the route's own bound, mirrored from its
    # :attr:`DeclaredRouteMetadata.max_body_refusal`; ``None`` = the middleware's own text.
    max_body_refusal: str | None = None
    # A per-route override of the rate-limit family the door charges, mirrored from the route's
    # :attr:`DeclaredRouteMetadata.rate_limit_family`. ``RateLimitMiddleware`` charges it over the
    # path-derived family, so a door whose cost class differs from its path-siblings keeps a disjoint
    # counter and budget; ``None`` = the family is derived from the path.
    rate_limit_family: str | None = None
    # The default budget of the route's rate-limit family, mirrored from the route's
    # :attr:`DeclaredRouteMetadata.rate_limit_budget`; ``None`` = the app-wide default applies.
    rate_limit_budget: RateLimitBudget | None = None


@dataclass(frozen=True)
class _ShapeEntry:
    """One owned ``/api`` route in the shape index.

    Carries its parsed shape, the methods it is SERVED on (``GET`` implies ``HEAD``), and its
    metadata (owner + public).
    """

    shape: Shape
    methods: frozenset[str]
    meta: RouteMetadata
