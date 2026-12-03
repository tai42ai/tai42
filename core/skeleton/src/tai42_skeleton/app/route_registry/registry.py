"""The process route registry.

Records and matches routes, stages the shape index, rolls back an owner, and audits epoch route preservation.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from dataclasses import replace

from pydantic import BaseModel
from tai42_contract.app import DeclaredRouteMetadata, RateLimitBudget
from tai42_contract.doors import UndeclaredDoorError
from tai42_kit.doors import lookup_door_staged
from tai42_kit.registry import StagedGeneration

from tai42_skeleton.access_control.path_canon import canonicalize_path
from tai42_skeleton.app.route_registry.metadata import (
    CORE_OWNER,
    CrossOwnerRouteCollisionError,
    EpochRouteAuditError,
    RouteDoorError,
    RouteMetadata,
    RouteOwner,
    _ShapeEntry,
)
from tai42_skeleton.app.route_registry.route_action import (
    JSON_MEDIA_TYPE,
    Handler,
    RouteAction,
    _resolve_route_action,
    _shape_specificity,
    derive_route_action,
)
from tai42_skeleton.app.route_shapes import collision, is_fallback_shape, overlap, parse_concrete, parse_shape


class RouteRegistry:
    """In-memory map of every registered route, keyed by ``(path, methods)``.

    Populated as a side effect of importing the router modules. Recording the
    same ``(path, methods)`` twice replaces the entry (a module re-import is
    idempotent), never accumulates duplicates.

    Alongside the append-only ``(path, methods)`` map the registry keeps a
    generation-scoped SHAPE INDEX of every handler route by parsed shape + served
    methods + owner. The index answers the cross-owner collision check at
    registration and the concrete-path ownership :meth:`match` the verifier's
    declared-public tier reads. Unlike ``_routes`` (a process-spine dedup map that
    is never rolled back), the shape index is STAGED per epoch build and committed
    atomically, so an uninstalled/remapped route leaves it the instant its module
    stops re-registering — the match and collision answers reflect exactly the
    generation the build assembled.
    """

    def __init__(self) -> None:
        """Initialize the empty route map, shape index, and owner-to-modules association."""
        self._routes: dict[tuple[str, tuple[str, ...]], RouteMetadata] = {}
        self._version = 0
        self._shapes: StagedGeneration[list[_ShapeEntry]] = StagedGeneration(list)
        # Per plugin owner, the import module(s) whose ``@custom_route`` registered its
        # routes — the module the handler is DEFINED in, which is the module whose
        # import fires the decorator. A plugin whose routes register in a SIBLING of its
        # manifest leaf (the leaf imports the sibling for the side-effect) records the
        # sibling here, so a reload can pop+reimport exactly that sibling under the
        # owner's binding and re-fire its decorators instead of leaving it cached.
        # Process-spine like ``_routes`` (never epoch-staged), so a reload reads the
        # association the live epoch registered.
        self._owner_route_modules: dict[RouteOwner, set[str]] = {}
        # The canonical path of the streamable-http transport the live serving app mounted
        # (see :meth:`record_mounted`'s ``control_plane``), or ``None`` before one is mounted.
        self._control_plane_mount: str | None = None

    @property
    def version(self) -> int:
        """The registry version, bumped by every :meth:`record` and every committed generation flip.

        A consumer that derives a table from the registry (the rate limiter's public-route coverage and its
        family budgets) can memoize against it and rebuild when a reload re-records the surface or commits a
        new generation. A re-import that records the SAME metadata still bumps it — a rebuild is idempotent,
        a stale table is not.
        """
        return self._version

    def record(
        self,
        *,
        path: str,
        methods: list[str],
        name: str | None,
        door: str,
        handler: Handler,
        summary: str,
        tags: list[str],
        authed: bool,
        request_model: type[BaseModel] | None,
        response_model: type[BaseModel] | None,
        query_model: type[BaseModel] | None = None,
        destructive: bool = False,
        action: RouteAction | None = None,
        self_service: bool = False,
        any_authenticated: bool = False,
        pre_auth: bool = False,
        declared: DeclaredRouteMetadata | None = None,
        owner: RouteOwner = CORE_OWNER,
        public: bool = False,
        no_body_reason: str | None = None,
        enveloped: bool = True,
        success_media_types: Mapping[str, tuple[str, ...]] | None = None,
        mount_base: str | None = None,
    ) -> None:
        """Record one route's metadata.

        A route in the ``/api/*`` spec surface supplies ``declared`` — the
        operation adapter passes an operation's metadata, and a native handler
        passes its own — so its behavioral properties come from a declaration,
        never a divination. A handler that declares nothing (a route outside the
        spec surface) records trivial defaults, since its behavioral metadata is
        never emitted. The per-method success media types are the route's own
        ``success_media_types`` declaration; a method it leaves out answers JSON.
        Raises loudly on a missing minimum-bar field so a route that fails to
        self-describe is caught at import, not in the gate. ``door`` must name a door the
        generation under construction holds, and a ``caller`` door takes only authenticated
        routes, a ``public`` door only public ones (:class:`RouteDoorError`).
        """
        if not summary:
            raise ValueError(f"route {'/'.join(methods)} {path} is missing a non-empty summary")
        if not tags:
            raise ValueError(f"route {'/'.join(methods)} {path} is missing at least one tag")
        if response_model is None:
            if not enveloped:
                raise ValueError(
                    f"route {'/'.join(methods)} {path} declares enveloped=False but no response_model — "
                    "a raw non-enveloped body still needs a real response_model to describe its schema"
                )
            if not (no_body_reason and no_body_reason.strip()):
                raise ValueError(
                    f"route {'/'.join(methods)} {path} declares no response_model and no no_body_reason — "
                    "declare a response model, or pass a non-blank no_body_reason for a route with no JSON body"
                )
        elif no_body_reason is not None:
            raise ValueError(
                f"route {'/'.join(methods)} {path} passes both a response_model and a no_body_reason — "
                "a route has a typed body OR is declared no-body, never both"
            )
        method_key = tuple(sorted(m.upper() for m in methods))
        _check_route_door(door, path, method_key, authed=authed)
        resolved_action = _resolve_route_action(action, method_key, path, authed)
        resolved_media_types = _resolve_success_media_types(path, method_key, success_media_types, enveloped=enveloped)
        if declared is None:
            reload_gated = False
            holds_writer_exit = False
            answers_leaving = False
            reads_body = False
            error_statuses: tuple[int, ...] = ()
            success_status = 200
            additional_success_statuses: tuple[int, ...] = ()
            max_body_bytes: int | None = None
            max_body_refusal: str | None = None
            request_media_types: tuple[str, ...] | None = None
            rate_limit_family: str | None = None
            rate_limit_budget: RateLimitBudget | None = None
        else:
            reload_gated = declared.reload_gated
            holds_writer_exit = declared.holds_writer_exit
            reads_body = declared.reads_body
            # A route holding the writer's exit answers the leaving ``503`` on a worker that decided
            # to leave, as does a route that declares it relays that refusal.
            answers_leaving = holds_writer_exit or declared.answers_leaving
            error_statuses = declared.error_statuses
            success_status = declared.success_status
            additional_success_statuses = declared.additional_success_statuses
            max_body_bytes = declared.max_body_bytes
            max_body_refusal = declared.max_body_refusal
            request_media_types = declared.request_media_types
            rate_limit_family = declared.rate_limit_family
            rate_limit_budget = declared.rate_limit_budget
            if rate_limit_budget is not None:
                _check_rate_limit_budget(path, rate_limit_budget)
        meta = RouteMetadata(
            path=path,
            methods=method_key,
            name=name or handler.__name__,
            summary=summary,
            description=inspect.cleandoc(handler.__doc__ or ""),
            tags=tuple(tags),
            authed=authed,
            request_model=request_model,
            response_model=response_model,
            query_model=query_model,
            reload_gated=reload_gated,
            holds_writer_exit=holds_writer_exit,
            answers_leaving=answers_leaving,
            reads_body=reads_body,
            error_statuses=error_statuses,
            success_status=success_status,
            additional_success_statuses=additional_success_statuses,
            success_media_types=resolved_media_types,
            action=resolved_action,
            door=door,
            destructive=destructive,
            self_service=self_service,
            any_authenticated=any_authenticated,
            pre_auth=pre_auth,
            owner=owner,
            mount_base=mount_base,
            public=public,
            no_body_reason=no_body_reason,
            enveloped=enveloped,
            max_body_bytes=max_body_bytes,
            max_body_refusal=max_body_refusal,
            request_media_types=request_media_types,
            rate_limit_family=rate_limit_family,
            rate_limit_budget=rate_limit_budget,
        )
        self._record_shape(meta, method_key)
        self._routes[path, method_key] = meta
        if owner.kind == "plugin":
            # Remember which import module registered this plugin route, keyed on the
            # owner a reload resolves from its mount binding, so the reload re-fires the
            # right module even when it is a sibling of the manifest leaf. Attribution
            # assumes the handler is DEFINED in the module whose import registers it: a
            # route registered from a module that does not define its handler is not
            # re-fired on reload and the epoch-build audit fails the reload loudly.
            self._owner_route_modules.setdefault(owner, set()).add(handler.__module__)
        self._version += 1

    def record_mounted(
        self, *, path: str, methods: list[str], name: str, door: str, summary: str, control_plane: bool = False
    ) -> None:
        """Record one path TEMPLATE served by a mounted ASGI app — an MCP transport route or the sub-MCP mount.

        Recorded as it is mounted, so the registry describes the whole served surface instead of leaving these
        paths to whichever handler route happens to also match them (the Studio SPA catch-all matches every GET).

        Always ``authed=True``: a mount serves protocol traffic behind its own credential
        gate, never a declared public route, so the flood limiter passes it through
        untouched rather than charging it to the public catch-all's family. It carries no
        feature tags, no models and no declared OpenAPI metadata — it self-describes
        nothing — and its ``mounted`` flag keeps it out of the handler-surface consumers
        (the per-tag role gate, the SPA-shell reserved derivation and its boot audit, the
        route listing the Roles page joins). The action-class is derived from the methods
        for completeness; no gate enforces it.

        A mounted record states what is mounted NOW, so re-mounting (every epoch rebuilds
        the serving app) replaces EVERY mounted record for the path — keyed on the path
        alone, unlike a handler registration — and bumps the version. Keying it on the
        method set as well would accumulate: an epoch that mounts a narrower set would
        leave the previous epoch's wider record standing beside the new one, still
        claiming methods this deployment no longer serves.

        ``control_plane=True`` marks the mount as the control-plane transport: its canonical
        path joins :meth:`control_plane_prefixes`, replacing the one a previous epoch mounted.
        ``door`` is the mounted surface's door, held to the same rule as :meth:`record`'s.
        """
        method_key = tuple(sorted(m.upper() for m in methods))
        _check_route_door(door, path, method_key, authed=True)
        for stale in [key for key, meta in self._routes.items() if key[0] == path and meta.mounted]:
            del self._routes[stale]
        self._routes[path, method_key] = RouteMetadata(
            path=path,
            methods=method_key,
            name=name,
            summary=summary,
            description="",
            tags=(),
            authed=True,
            request_model=None,
            response_model=None,
            reload_gated=False,
            holds_writer_exit=False,
            answers_leaving=False,
            reads_body=False,
            error_statuses=(),
            success_status=200,
            additional_success_statuses=(),
            success_media_types={},
            action=derive_route_action(method_key),
            door=door,
            mounted=True,
        )
        if control_plane:
            self._control_plane_mount = canonicalize_path(path)
        self._version += 1

    def control_plane_prefixes(self) -> tuple[str, ...]:
        """The path prefixes of the control plane: ``/api`` plus the mounted streamable-http transport.

        The transport's path is the one the live serving app recorded (``/mcp`` by default,
        the configured path otherwise); before any is mounted, or on an SSE-only transport,
        the set is ``/api`` alone. The sub-MCP mount and the SSE paths are not in it: they are
        mounted surfaces the declared-protection tier resolves. The SPA shell never answers
        under these prefixes.
        """
        if self._control_plane_mount is None:
            return ("/api",)
        return ("/api", self._control_plane_mount)

    def mark_raw_path_matched(self, path_prefix: str) -> None:
        """Mark every recorded route whose template starts with ``path_prefix`` as raw-path-matched.

        So the access-control resolver knows these routes — and ONLY these — may resolve a request whose
        canonical path carries an encoded slash.

        Called by ``HttpSurface.use_raw_path_key`` alongside the served-router upgrade, so
        the authz metadata and the serving router are marked at the SAME seam and can never
        diverge. Idempotent, and re-applied every epoch (a reload re-imports the routers
        and re-calls ``use_raw_path_key``), so a route re-registered by a reload is re-marked.
        """
        for key, meta in list(self._routes.items()):
            if meta.path.startswith(path_prefix) and not meta.raw_path_matched:
                self._routes[key] = replace(meta, raw_path_matched=True)
        self._version += 1

    def routes(self) -> list[RouteMetadata]:
        """Every recorded route, ordered by path then methods for a stable spec."""
        return [self._routes[key] for key in sorted(self._routes)]

    # -- shape index (cross-owner collision + concrete-path ownership) ----------

    @staticmethod
    def _served_methods(method_key: tuple[str, ...]) -> frozenset[str]:
        """The methods a route is served on — ``GET`` implies ``HEAD`` (Starlette adds it).

        So a public GET route answers HEAD probes on the same tier.
        """
        declared = frozenset(method_key)
        return declared | {"HEAD"} if "GET" in declared else declared

    def _shape_target(self) -> list[_ShapeEntry]:
        """The write-target shape list: the staged generation during an epoch build, else the committed live one.

        Cold boot writes committed directly.
        """
        return self._shapes.write_target()

    def _record_shape(self, meta: RouteMetadata, method_key: tuple[str, ...]) -> None:
        """Index one handler route by shape, raising on a cross-owner collision.

        Every handler route of any path shape is indexed so the ownership :meth:`match` answers
        for it. Two kinds stay out: a MOUNTED surface (served behind the mount's own credential
        gate, not a handler), and a BARE REST-CONVERTER fallback (``/{name:path}`` — see
        :func:`is_fallback_shape`), which claims no path of its own and is governed by the
        gate's fallback tier instead.
        """
        shape = parse_shape(meta.path)
        if meta.mounted or is_fallback_shape(shape):
            return
        served = self._served_methods(method_key)
        target = self._shape_target()
        for entry in target:
            if entry.meta.owner != meta.owner and collision(shape, served, entry.shape, entry.methods):
                raise CrossOwnerRouteCollisionError(
                    f"route {'/'.join(method_key)} {meta.path} (owner {meta.owner}) collides with "
                    f"{'/'.join(sorted(entry.methods))} {entry.meta.path} (owner {entry.meta.owner}) — "
                    "one owner per route shape; remap the mount base to resolve"
                )
        target[:] = [e for e in target if not (e.meta.path == meta.path and e.methods == served)]
        target.append(_ShapeEntry(shape=shape, methods=served, meta=meta))

    def api_shape_index(self) -> list[_ShapeEntry]:
        """The committed shape generation — each entry's parsed shape, served methods, and owning metadata.

        Covers EVERY indexed handler route, not just the ``/api`` surface the name records: a
        non-``/api`` core route rides the same generation. The marketplace install pre-flight and
        preview door read it to collision-check a candidate ``/api`` route against exactly the
        ownership the live epoch serves (unlike :meth:`routes`, whose dedup map keeps an
        uninstalled plugin's stale entry); a candidate ``/api`` shape can only overlap another
        ``/api`` shape, so the non-``/api`` entries present here never collide with one.
        """
        return list(self._shapes.committed())

    def live_routes(self) -> list[RouteMetadata]:
        """The routes the committed generation serves: the shape index's metadata, in path then method order."""
        return self._generation_routes(self._shapes.committed())

    def pending_routes(self) -> list[RouteMetadata]:
        """The routes of the generation being built: the staged one during an epoch build, else the committed one."""
        return self._generation_routes(self._shape_target())

    @staticmethod
    def _generation_routes(entries: list[_ShapeEntry]) -> list[RouteMetadata]:
        """One metadata row per indexed route of ``entries``, in path then method order."""
        return [entry.meta for entry in sorted(entries, key=lambda e: (e.meta.path, e.meta.methods))]

    def match(self, path: str, method: str) -> RouteMetadata | None:
        """The registered handler route that OWNS the concrete request ``(path, method)``, or ``None``.

        Deterministic: cross-owner shapes never overlap, so at most one owner matches; among a single
        owner's overlapping shapes the most specific (most literal segments) wins.
        """
        concrete = parse_concrete(path)
        best: _ShapeEntry | None = None
        for entry in self._shapes.committed():
            if method not in entry.methods or not overlap(concrete, entry.shape):
                continue
            # Strict ``>`` keeps the FIRST-registered entry on an equal-specificity,
            # same-owner, same-method overlap, and this MUST equal Starlette's first-match:
            # the declared-public tier reads this match, so the authed route of such an
            # overlap must be registered before the public one, else an authed route resolves
            # public.
            if best is None or _shape_specificity(entry.shape) > _shape_specificity(best.shape):
                best = entry
        return best.meta if best is not None else None

    def serves_operation(self, name: str) -> bool:
        """Whether the committed route generation serves a core handler route registered for operation ``name``."""
        return any(e.meta.owner == CORE_OWNER and e.meta.name == name for e in self._shapes.committed())

    def begin_shape_staging(self) -> None:
        """Open a fresh staged shape generation for an epoch build.

        The committed live one keeps answering match/collision until the atomic commit.
        """
        self._shapes.begin()

    def commit_shape_staging(self) -> None:
        """Promote the staged shape generation to committed — one reference flip in the build's no-await swap.

        Bumps :attr:`version`: the committed generation changes here, so a table memoized on the version rebuilds.
        """
        self._shapes.commit()
        self._version += 1

    def abort_shape_staging(self) -> None:
        """Drop the staged shape generation on a failed build; the committed live one is untouched."""
        self._shapes.abort()

    def reset_shape_index(self) -> None:
        """Clear the write-target shape generation before a registration pass re-records it.

        The staged one during a build, the committed one at boot.
        """
        self._shape_target().clear()

    def rollback_owner(self, owner: RouteOwner) -> None:
        """Deregister EVERY route this owner recorded — from the dedup map and the write-target shape generation.

        So a module whose import/bind/verify failed leaves no trace the match/collision surface or the
        OpenAPI enumeration can see. Paired by the caller with the FastMCP route-table rollback so all
        three surfaces drop the module together.

        Keyed on the plugin owner identity, which is one-to-one with a bound module,
        so it removes exactly that module's rows (including any stale prior-epoch
        ``_routes`` entry the failed pass did not re-record). Refuses the core owner:
        core routes share one owner and are not owner-isolable, so a core rollback
        would nuke the whole native surface — a misuse.
        """
        if owner.kind != "plugin":
            raise ValueError(f"rollback_owner refuses the {owner.kind} owner — only a plugin owner is rollable")
        self._routes = {key: meta for key, meta in self._routes.items() if meta.owner != owner}
        target = self._shape_target()
        target[:] = [entry for entry in target if entry.meta.owner != owner]
        # Drop the owner's recorded route module(s) too: a rolled-back owner registers
        # nothing, so a later reload must not pop+reimport a module attributed to a run
        # that left no route standing.
        self._owner_route_modules.pop(owner, None)
        self._version += 1

    def owner_route_modules(self, owner: RouteOwner) -> frozenset[str]:
        """The import module(s) that registered ``owner``'s routes on the live epoch.

        The modules a reload must pop+reimport under the owner's binding so their ``@custom_route``
        decorators re-fire. Empty for an owner that registered no route yet (a first boot, or a
        never-loaded plugin). The reload uses this to re-fire ONLY the owner's own route-registering
        module(s), never a wider set.
        """
        return frozenset(self._owner_route_modules.get(owner, frozenset()))

    def audit_plugin_routes_preserved(self, expected_owners: set[RouteOwner]) -> None:
        """Guard the epoch rebuild against a SILENT plugin-route unmount.

        An epoch build re-imports the manifest modules to re-fire their route
        registrations into the STAGED generation. A plugin whose route lives in a
        sibling of its manifest leaf can silently fail to re-register (the sibling
        stayed cached in ``sys.modules``), dropping every one of that plugin's routes
        from the generation about to be committed — a 404 until process restart.

        Called during the build, BEFORE the atomic commit, with ``expected_owners``
        the plugin owners the NEW manifest still declares routes for. For each such
        owner that served a route in the live (committed) generation, the staged
        generation must serve at least one — else this raises so the build discards
        the staged generation and the OLD epoch keeps serving.

        Precise by construction: a plugin dropped from the manifest, or one whose new
        spec declares no routes, is not in ``expected_owners`` and never trips the
        guard; a remap or an update that keeps at least one route still passes (an
        owner's routes are all in one binding, so the sibling-cache bug drops them
        all-or-nothing). A no-op outside an epoch build (no staged generation).
        """
        if not self._shapes.staging:
            return
        staged_owners = {entry.meta.owner for entry in self._shapes.write_target()}
        committed_plugin_owners = {
            entry.meta.owner for entry in self._shapes.committed() if entry.meta.owner.kind == "plugin"
        }
        dropped = sorted(
            f"{owner.owner_ref}:{owner.item_name}"
            for owner in committed_plugin_owners & expected_owners
            if owner not in staged_owners
        )
        if dropped:
            raise EpochRouteAuditError(
                "epoch rebuild dropped every HTTP route of plugin(s) still declared in the manifest: "
                f"{dropped} — their route-registering module did not re-register on reload; refusing to "
                "commit a route-dropping epoch (the previous epoch keeps serving)"
            )


def _check_route_door(door: str, path: str, methods: tuple[str, ...], *, authed: bool) -> None:
    """Refuse a route naming an undeclared door, or one whose publicness its door's identity contradicts."""
    route = f"{'/'.join(methods)} {path}"
    try:
        declaration = lookup_door_staged(door)
    except UndeclaredDoorError as exc:
        raise RouteDoorError(f"route {route} names door {door!r}, which the door registry does not hold") from exc
    if declaration.identity == "caller" and not authed:
        raise RouteDoorError(
            f"route {route} is public but its door {door!r} declares identity 'caller': a public route binds no caller"
        )
    if declaration.identity == "public" and authed:
        raise RouteDoorError(
            f"route {route} is authenticated but its door {door!r} declares identity 'public', which reads no principal"
        )


def _check_rate_limit_budget(path: str, budget: RateLimitBudget) -> None:
    """Refuse a non-positive budget, and a budget on a route that owns no shape to be read from."""
    if budget.limit <= 0 or budget.burst <= 0:
        raise ValueError(f"route {path}: rate_limit_budget limit and burst must be positive")
    if is_fallback_shape(parse_shape(path)):
        raise ValueError(
            f"route {path}: a bare rest-converter fallback route cannot declare rate_limit_budget — it owns no shape"
        )


def _resolve_success_media_types(
    path: str,
    method_key: tuple[str, ...],
    declared: Mapping[str, tuple[str, ...]] | None,
    *,
    enveloped: bool,
) -> dict[str, tuple[str, ...]]:
    """Each method's success media types: the route's declaration, ``application/json`` for one it leaves out.

    Keys are the route's upper-cased methods. A key outside them, an empty tuple, and a non-JSON
    type on a raw (``enveloped=False``) JSON body are registration errors.
    """
    declared = declared or {}
    for key, media_types in declared.items():
        if key not in method_key:
            raise ValueError(
                f"route {path}: success_media_types names method {key!r}, which the route does not serve "
                f"(methods: {', '.join(method_key)})"
            )
        if not media_types:
            raise ValueError(f"route {path}: success_media_types for {key!r} must name at least one media type")
        if not enveloped and any(media != JSON_MEDIA_TYPE for media in media_types):
            raise ValueError(
                f"route {path}: success_media_types for {key!r} names a non-JSON type on an enveloped=False route "
                "— a raw body described by its response_model is JSON"
            )
    return {method: tuple(declared.get(method, (JSON_MEDIA_TYPE,))) for method in method_key}


# The one process-wide registry. ``HttpSurface.custom_route`` records into it;
# the emitter and the parity gate read it via ``load_api_routes``.
route_registry = RouteRegistry()
