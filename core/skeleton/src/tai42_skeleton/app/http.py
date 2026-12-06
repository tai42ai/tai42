"""HTTP delivery surface — the impl body behind the ``app.http`` facet.

Owns the ASGI middleware stack registered via ``@app.http.middleware`` and the
custom-route passthrough; :meth:`finalize` applies the stack (plus the sub-MCP
mount) around whichever ASGI app the launch surface builds.
"""

import functools
import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from tai42_contract.app import HostedUiPaths

from tai42_skeleton.app.mount_map import MountBinding, MountRegistrationError, current_mount_binding, note_registered
from tai42_skeleton.app.raw_path_route import RawPathRoute, SpaFallbackRoute
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.app.route_registry import CORE_OWNER, MOUNT_METHODS, RouteOwner, route_registry
from tai42_skeleton.app.sub_mcp_app import SUB_MCP_DOOR
from tai42_skeleton.app.writer_exit import WorkerLeavingError, current_writer_exit_scope
from tai42_skeleton.plugins.settings import hosted_ui_settings
from tai42_skeleton.settings.public_base_url import public_base_url_settings

if TYPE_CHECKING:
    from tai42_contract.app import DeclaredRouteMetadata

    from tai42_skeleton.app.route_registry import RouteAction
    from tai42_skeleton.app.server import TaiMCP


def _fastmcp_route_table(fast_mcp: object) -> list[BaseRoute] | None:
    """The live additional-HTTP-route list a FastMCP server serves, or ``None`` for an object keeping none.

    FastMCP affords no public accessor for that list: its ``custom_route`` appends to it and its
    route reader returns a copy, so the in-place edits this surface owns (raw-path upgrade, SPA
    fallback, module savepoint and rollback) read it here and only here. An offline stand-in
    (metadata capture, route discovery) keeps no table and yields ``None``.
    """
    return getattr(fast_mcp, "_additional_http_routes", None)


def plugin_owner(binding: MountBinding) -> RouteOwner:
    """The route owner identity a declared plugin route records under — one per bound module.

    The SINGLE source of that identity, shared by ``custom_route`` (which stamps it on each recorded row),
    the rollback (which deregisters by it), and the reload's route-preservation audit (which resolves
    expected owners through it), so they never drift.
    """
    return RouteOwner(kind="plugin", owner_ref=binding.owner_ref, item_name=binding.item_name)


def record_sub_mcp_mount(prefix: str) -> None:
    """Record the sub-MCP router's served surface as a mounted, credential-gated one.

    Everything BENEATH the mount prefix (what a Starlette ``Mount`` serves) is recorded, so the registry
    describes it instead of leaving its GETs to the Studio SPA catch-all that also matches them
    (see :meth:`RouteRegistry.record_mounted`).
    """
    route_registry.record_mounted(
        path=f"{prefix.rstrip('/')}/{{path:path}}",
        methods=MOUNT_METHODS,
        name="sub_mcp_mount",
        door=SUB_MCP_DOOR.name,
        summary="Sub-MCP app mount",
    )


def _reload_gated(fn: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    """``fn`` refusing with the reload gate's retriable ``503`` while a config reload holds the gate."""

    @functools.wraps(fn)
    async def gated(request: Request) -> Response:
        if reload_gate.reloading:
            return reload_gate.reject_response()
        return await fn(request)

    return gated


def _holding_writer_exit(
    fn: Callable[[Request], Awaitable[Response]], change: str
) -> Callable[[Request], Awaitable[Response]]:
    """``fn`` holding the worker's exit for ``change`` from before it runs.

    On a worker that decided to leave it is refused with the leaving ``503`` before ``fn`` runs.
    """

    @functools.wraps(fn)
    async def held(request: Request) -> Response:
        from tai42_skeleton.app import instance

        try:
            current_writer_exit_scope(change).hold_exit(instance.app.bus, change)
        except WorkerLeavingError as exc:
            return JSONResponse({"error": exc.message, **exc.extra}, status_code=exc.status)
        return await fn(request)

    return held


def _mount_before_spa_fallback(routes: list[BaseRoute], mount: Mount) -> None:
    """Place ``mount`` immediately before the SPA catch-all in ``routes``, or last when none is mounted."""
    spa_index = next((index for index, route in enumerate(routes) if isinstance(route, SpaFallbackRoute)), None)
    if spa_index is None:
        routes.append(mount)
    else:
        routes.insert(spa_index, mount)


class HttpSurface:
    """Middleware + custom-route registration over the app's FastMCP server."""

    def __init__(self, app: "TaiMCP") -> None:
        """Bind the FastMCP ``app`` this surface registers middleware and custom routes on."""
        self._app = app
        # Keyed by the middleware class's qualified name so a module re-import
        # (each start() re-imports the middleware modules) replaces rather than
        # accumulates its entry — insertion order, hence stack order, is kept —
        # while a construction-time (build_app) middleware persists across
        # reloads.
        self._middlewares: dict[str, Middleware] = {}

    def _register_middleware(self, cls: type, options: dict[str, Any]) -> None:
        # starlette's ``Middleware`` over-constrains ``cls`` to its private
        # ``_MiddlewareFactory`` protocol; a user middleware class is a valid
        # factory at runtime.
        key = f"{cls.__module__}.{cls.__qualname__}"
        self._middlewares[key] = Middleware(cast(Any, cls), **options)

    def middleware(self, cls: type | None = None, **options: Any):
        """Register ``cls`` as app middleware, callable directly or as a class decorator."""
        if cls and inspect.isclass(cls):
            self._register_middleware(cls, options)
            return cls

        def decorator(inner_cls):
            self._register_middleware(inner_cls, options)
            return inner_cls

        return decorator

    def custom_route(
        self,
        path: str,
        methods: list[str],
        name: str | None = None,
        include_in_schema: bool = True,
        *,
        door: str,
        summary: str,
        tags: list[str],
        response_model: type[BaseModel] | None,
        request_model: type[BaseModel] | None = None,
        query_model: type[BaseModel] | None = None,
        authed: bool | None = None,
        destructive: bool = False,
        action: "RouteAction | None" = None,
        self_service: bool = False,
        any_authenticated: bool = False,
        pre_auth: bool = False,
        declared: "DeclaredRouteMetadata | None" = None,
        no_body_reason: str | None = None,
        enveloped: bool = True,
        success_media_types: Mapping[str, tuple[str, ...]] | None = None,
    ) -> Callable[[Callable[[Request], Awaitable[Response]]], Callable[[Request], Awaitable[Response]]]:
        """Register the handler with FastMCP AND record its OpenAPI metadata.

        The route serves unchanged by the registration; the metadata (summary, tags,
        request/response models, auth) is the source of truth the OpenAPI emitter
        and its coverage gate read. See :class:`tai42_contract.app.facets.AppHttp`.

        A route registered through the operations adapter passes ``destructive``
        (emitted as ``x-destructive``) and ``declared`` (its behavioral
        properties, taken from the operation's metadata rather than divined from
        the adapter closure's source).

        When the importing module carries a mount binding (a declared plugin
        route), ``path`` is RELATIVE and the route resolves from the declaration:
        the served path is ``/api/`` + the mount base + ``path``, ``authed`` is the
        negation of the declared ``public`` flag, and the owner is the plugin. A
        row not declared in the plugin's ``tai-plugin.yml`` — or an explicit
        ``authed`` argument on a declared route, or any route from a route-less
        item's module — is a registration error. Off a binding (a core/operator
        route) ``path`` is absolute and ``authed`` defaults to ``True``.

        ``pre_auth`` requires the resolved route to be public and ``any_authenticated``
        requires it to be authenticated; a contradiction is a ``ValueError``.

        A route declaring ``reload_gated`` is served — and returned — wrapped: while a config
        reload holds the gate it answers the retriable reload ``503`` without entering the
        handler. A route declaring ``holds_writer_exit`` is served — and returned — holding the
        worker's exit for its ``summary`` from before the body is read and the handler runs, and
        answers the leaving ``503`` without entering the handler on a worker that decided to
        leave; the reload gate is outermost, so a request it refuses takes no hold. The registry
        records the undecorated handler.
        """
        binding = current_mount_binding()
        if binding is not None:
            if binding.forbidden:
                raise MountRegistrationError(
                    f"item {binding.item_name!r} of plugin {binding.owner_ref!r} declares no routes in "
                    f"tai-plugin.yml but registers {'/'.join(methods)} {path}"
                )
            if authed is not None:
                raise MountRegistrationError(
                    f"declared plugin route {'/'.join(methods)} {path} (item {binding.item_name!r}) passed an "
                    "explicit authed= — the tai-plugin.yml public flag is the single source of that decision"
                )
            method_set = frozenset(m.upper() for m in methods)
            decl = binding.find_route(path, method_set)
            if decl is None:
                raise MountRegistrationError(
                    f"plugin {binding.owner_ref!r} item {binding.item_name!r} registers route "
                    f"{'/'.join(methods)} {path} not declared in its tai-plugin.yml routes"
                )
            note_registered(path, method_set)
            resolved_path = binding.resolved_path(path)
            resolved_authed = not decl.public
            resolved_public = decl.public
            owner = plugin_owner(binding)
            mount_base: str | None = binding.resolved_path("")
        else:
            resolved_path = path
            resolved_authed = True if authed is None else authed
            resolved_public = not resolved_authed
            owner = CORE_OWNER
            mount_base = None
        if pre_auth and not resolved_public:
            raise ValueError(f"route {resolved_path!r} declares pre_auth=True but is authenticated")
        if any_authenticated and resolved_public:
            raise ValueError(f"route {resolved_path!r} declares any_authenticated=True but is public")

        fastmcp_route = self._app._fast_mcp.custom_route(resolved_path, methods, name, include_in_schema)

        def decorator(fn: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
            route_registry.record(
                path=resolved_path,
                methods=methods,
                name=name,
                door=door,
                handler=fn,
                summary=summary,
                tags=tags,
                authed=resolved_authed,
                request_model=request_model,
                response_model=response_model,
                query_model=query_model,
                destructive=destructive,
                action=action,
                self_service=self_service,
                any_authenticated=any_authenticated,
                pre_auth=pre_auth,
                declared=declared,
                owner=owner,
                mount_base=mount_base,
                public=resolved_public,
                no_body_reason=no_body_reason,
                enveloped=enveloped,
                success_media_types=success_media_types,
            )
            served = fn
            if declared is not None and declared.holds_writer_exit:
                served = _holding_writer_exit(fn, summary)
            if declared is not None and declared.reload_gated:
                served = _reload_gated(served)
            return fastmcp_route(served)

        return decorator

    def use_raw_path_key(self, path_prefix: str) -> None:
        """Upgrade every already-registered route under ``path_prefix`` to a :class:`RawPathRoute`.

        It then matches against the raw request path: a path parameter whose values carry ``/``
        (a state record's ``{key}``) stays ONE segment when the client percent-encodes the slash,
        instead of splitting once the ASGI server has decoded ``%2F``; the matched parameters are
        decoded once after the match. Called AFTER the routes are registered, over their shared prefix,
        so a family of doors (the plain record doors and their sub-actions) is covered at one seam.

        This surface owns every write into the FastMCP additional-route table (see
        ``route_table_savepoint``), so it owns the in-place upgrade too; each upgrade keeps
        the row's position, so a bound-module savepoint/rollback is unaffected.

        The route-registry metadata is marked raw-path-matched at the same seam (so the
        access-control resolver reasons on the same form the router matches, and fails
        closed for an encoded-slash request on any other route). An OFFLINE stand-in
        (metadata capture, route discovery) serves no request and keeps no route table, so
        only the registry marking runs there — the served-router upgrade is skipped. A REAL
        served ``FastMCP`` that exposes no route table is a torn surface: raise rather than
        silently leave the record doors matched on the decoded path.
        """
        from fastmcp import FastMCP

        route_registry.mark_raw_path_matched(path_prefix)
        fast_mcp = self._app._fast_mcp
        routes = _fastmcp_route_table(fast_mcp)
        if routes is None:
            if isinstance(fast_mcp, FastMCP):
                raise RuntimeError(
                    "use_raw_path_key: the served FastMCP exposes no additional-route table; "
                    "the raw-path record doors would silently match on the decoded path"
                )
            return
        for index, route in enumerate(routes):
            if isinstance(route, Route) and route.path.startswith(path_prefix) and not isinstance(route, RawPathRoute):
                routes[index] = RawPathRoute(
                    route.path,
                    endpoint=route.endpoint,
                    methods=sorted(route.methods) if route.methods else None,
                    name=route.name,
                    include_in_schema=route.include_in_schema,
                )

    def use_spa_fallback_route(self, path: str) -> None:
        """Upgrade the registered SPA catch-all at ``path`` to a :class:`SpaFallbackRoute` in place.

        Its :meth:`~SpaFallbackRoute.matches` then returns ``Match.NONE`` for a control-plane
        path, so an unknown one falls to the router's native 404 and a known route keeps its 405;
        the route's ``custom_route`` registration and methods are unchanged — only its match narrows,
        and its route-registry row is marked the same way
        (:meth:`~tai42_skeleton.app.route_registry.RouteRegistry.mark_control_plane_excluded`) so every
        table attributing a request to it excludes the control plane too. Called AFTER the route is
        registered and idempotent: a route
        already a :class:`SpaFallbackRoute` is left as it is.

        This surface owns every write into the FastMCP additional-route table (see
        ``route_table_savepoint``), so it owns the in-place upgrade too; the upgrade keeps the
        row's position, so a bound-module savepoint/rollback is unaffected. An OFFLINE stand-in
        serves no request and keeps no route table, so the upgrade is skipped there. A REAL served
        ``FastMCP`` that exposes no route table is a torn surface: raise rather than silently leave
        the catch-all matching ``/api``/``/mcp``.
        """
        from fastmcp import FastMCP

        route_registry.mark_control_plane_excluded(path)
        fast_mcp = self._app._fast_mcp
        routes = _fastmcp_route_table(fast_mcp)
        if routes is None:
            if isinstance(fast_mcp, FastMCP):
                raise RuntimeError(
                    "use_spa_fallback_route: the served FastMCP exposes no additional-route table; "
                    "the SPA catch-all would keep matching control-plane paths"
                )
            return
        for index, route in enumerate(routes):
            if isinstance(route, Route) and route.path == path and not isinstance(route, SpaFallbackRoute):
                routes[index] = SpaFallbackRoute(
                    route.path,
                    endpoint=route.endpoint,
                    methods=sorted(route.methods) if route.methods else None,
                    name=route.name,
                    include_in_schema=route.include_in_schema,
                )

    def mount_base(self) -> str:
        """The resolved absolute mount base of the module importing now.

        It is ``/api/`` plus the mount binding's base, no trailing slash. Raises off a binding (a
        core or operator-authored module) or from a route-less item's module — neither owns a declared
        mount. See :class:`tai42_contract.app.facets.AppHttp`.
        """
        binding = current_mount_binding()
        if binding is None:
            raise MountRegistrationError(
                "mount_base() called with no mount binding present — a core or operator-authored module "
                "owns no declared mount base"
            )
        if binding.forbidden:
            raise MountRegistrationError(
                f"item {binding.item_name!r} of plugin {binding.owner_ref!r} declares no routes in "
                "tai-plugin.yml, so it has no mount base"
            )
        return binding.resolved_path("")

    def _served_route_table(self) -> list[BaseRoute]:
        """The served FastMCP's live route table; a server keeping none is a torn surface and raises."""
        routes = _fastmcp_route_table(self._app._fast_mcp)
        if routes is None:
            raise RuntimeError("the served FastMCP exposes no additional-route table")
        return routes

    def public_base_url(self) -> str | None:
        """The deployment's public address (``TAI_PUBLIC_BASE_URL``), normalised; ``None`` while unset."""
        return public_base_url_settings().base_url

    def hosted_ui(self) -> HostedUiPaths:
        """The page addresses of the hosted UI, as the deployment declares them (``HOSTED_UI_*``)."""
        return hosted_ui_settings().paths()

    def route_table_savepoint(self) -> int:
        """The current length of the FastMCP additional-route table — a plugin-import savepoint.

        Captured BEFORE a bound module imports. A module import
        only ever APPENDS routes (one per ``custom_route``), so truncating back to this
        length drops exactly the routes that module registered and nothing earlier.

        Reads the route list through :func:`_fastmcp_route_table` because FastMCP affords no
        route-removal API; this surface already owns every write into that list, so it owns
        the savepoint too.
        """
        return len(self._served_route_table())

    def rollback_module_routes(self, binding: MountBinding, savepoint: int) -> None:
        """Undo every route a failed bound module registered, across all three surfaces.

        So ``RouteRegistry.match()``, the cross-owner collision math, and the OpenAPI enumeration all
        see nothing from it: truncate the FastMCP route table back to ``savepoint`` and deregister every
        ``route_registry`` row owned by the module.

        Fires for BOTH failure shapes — a ``custom_route`` that raised mid-import
        (undeclared row / explicit ``authed=`` / route-less item) and a post-import
        ``_verify_all_registered`` raise — since both leave the rows committed before
        the fault standing. A misused savepoint (outside the current table) raises.
        """
        routes = self._served_route_table()
        if not 0 <= savepoint <= len(routes):
            raise ValueError(f"route-table savepoint {savepoint} is outside the current table of {len(routes)} routes")
        del routes[savepoint:]
        route_registry.rollback_owner(plugin_owner(binding))

    def finalize(self, app):
        """Mount the sub-MCP router and wrap the registered middleware stack.

        The sub-MCP mount is matched immediately before the Studio SPA catch-all, so a request
        under the mount prefix that no other route claims reaches the sub-MCP router whatever
        its method (the GET-only catch-all would otherwise answer a sub-app's GET stream).
        Every other route keeps its place ahead of the mount.

        ``app`` is the FastMCP-built ASGI app whose lifespan drives the
        streamable-http session-manager task group. Middleware wrappers are plain
        ASGI callables that expose neither ``app``'s ``router`` nor its lifespan,
        so the lifespan-bearing app is recorded on the returned object as
        ``mcp_lifespan_app``. A caller that must enter the lifespan by hand (the
        mounted worker, whose dispatch swallows the lifespan scope) reads it there
        so the FastMCP lifespan is entered regardless of any middleware wrapping.
        """
        lifespan_app = app
        prefix = self._app._mcp_sub_app_router.root_prefix
        _mount_before_spa_fallback(app.router.routes, Mount(prefix, app=self._app._mcp_sub_app_router))
        record_sub_mcp_mount(prefix)

        for mw in self._middlewares.values():
            cls, args, kwargs = mw
            app = cls(app, *args, **kwargs)

        app.mcp_lifespan_app = lifespan_app
        return app


def http_surface() -> HttpSurface:
    """The bound concrete :class:`HttpSurface`, carrying the ``declared`` / ``destructive`` metadata seam.

    A native ``/api/*`` handler registers through this so it can declare its
    OpenAPI metadata explicitly (its ``reload_gated`` / ``reads_body`` / error
    statuses / success status), the same way the operation adapter reaches the
    surface. It resolves the concrete surface whichever way the bound app exposes
    it: the offline spec harness binds it as ``tai42_app.http``; the concrete
    server exposes it as ``_http_surface``.
    """
    from tai42_contract.app import tai42_app

    # The concrete server exposes the surface as ``_http_surface``; the offline spec
    # harness binds an app whose ``.http`` IS the ``HttpSurface`` directly. Either
    # way the resolved object is a concrete ``HttpSurface`` carrying the seam.
    surface = getattr(tai42_app, "_http_surface", None)
    if surface is None:
        surface = tai42_app.http
    return cast("HttpSurface", surface)
